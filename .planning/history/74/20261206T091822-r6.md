# Functional requirements and acceptance criteria

## FR-001 Actions

Route `/actions`

Observed controls: `distr/gui/web/templates/actions/actions.html`

This draft shows 4 of 4 recorded fields and 2 of 3 recorded actions. Review the remaining controls in the cited sources.

- AC-001.1: Given the intended actor and access rules are confirmed, when `/actions` is opened within those rules, then the Actions experience is available without a server error.
- AC-001.2: Given the Actions form, when the user provides a valid `Search actions...`, then the value is accepted by the page.
- AC-001.3: Given the Actions form, when the user provides a valid `Type a word...`, then the value is accepted by the page.
- AC-001.4: Given the Actions form, when the user provides a valid `What does this action do?`, then the value is accepted by the page.
- AC-001.5: Given the Actions form, when the user provides a valid `Enter your instruction here...`, then the value is accepted by the page.
- AC-001.6: Given the Actions form contains an invalid value, when the field loses focus or the form is submitted, then an inline error appears beside the field and the user's input remains.
- AC-001.7: Given the Actions form has unsaved changes, when the user closes it or navigates away, then an unsaved-changes warning appears and the form remains open until the user explicitly saves or discards.
- AC-001.8: Given create and edit are available for Actions, when either action opens, then both use the same form component and the container follows the global `ui-ux-principles` skill's Fixed CRUD flow.
- AC-001.9: Given the Actions form is presented in a modal, when it opens and closes, then focus is trapped while open and returns to the triggering element on close, with no stacked modal.
- AC-001.10: Given a Actions save succeeds, when the form closes, then the user returns to the originating view with the changed record visible and briefly highlighted.
- AC-001.11: Given the Actions page, when the user activates `+ Add Action`, then the expected navigation or submit action runs.
- AC-001.12: Given the Actions page, when the user activates `+ Create New Action`, then the expected navigation or submit action runs.

## FR-002 Chat

Route `/agents`

Observed controls: `distr/gui/web/templates/chat/chat.html`

This draft shows 4 of 5 recorded fields and 2 of 3 recorded actions. Review the remaining controls in the cited sources.

- AC-002.1: Given the intended actor and access rules are confirmed, when `/agents` is opened within those rules, then the Chat experience is available without a server error.
- AC-002.2: Given the Chat form, when the user provides a valid `Send message...`, then the value is accepted by the page.
- AC-002.3: Given the Chat form, when the user provides a valid `Uses voice name`, then the value is accepted by the page.
- AC-002.4: Given the Chat form, when the user provides a valid `Uses agent names`, then the value is accepted by the page.
- AC-002.5: Given the Chat form, when the user provides a valid `E.g. My Voice`, then the value is accepted by the page.
- AC-002.6: Given the Chat form contains an invalid value, when the field loses focus or the form is submitted, then an inline error appears beside the field and the user's input remains.
- AC-002.7: Given the Chat form has unsaved changes, when the user closes it or navigates away, then an unsaved-changes warning appears and the form remains open until the user explicitly saves or discards.
- AC-002.8: Given create and edit are available for Chat, when either action opens, then both use the same form component and the container follows the global `ui-ux-principles` skill's Fixed CRUD flow.
- AC-002.9: Given the Chat form is presented in a modal, when it opens and closes, then focus is trapped while open and returns to the triggering element on close, with no stacked modal.
- AC-002.10: Given a Chat save succeeds, when the form closes, then the user returns to the originating view with the changed record visible and briefly highlighted.
- AC-002.11: Given the Chat page, when the user activates `0%`, then the expected navigation or submit action runs.
- AC-002.12: Given the Chat page, when the user activates `Load`, then the expected navigation or submit action runs.

## FR-005 Studio

Route `/calendar`

Observed controls: `distr/gui/web/templates/workflows/studio.html`

This draft shows 0 of 0 recorded fields and 2 of 3 recorded actions. Review the remaining controls in the cited sources.

- AC-005.1: Given the intended actor and access rules are confirmed, when `/calendar` is opened within those rules, then the Studio experience is available without a server error.
- AC-005.2: Given the Studio page, when the user activates `Stop`, then the expected navigation or submit action runs.
- AC-005.3: Given the Studio page, when the user activates `Conversation`, then the expected navigation or submit action runs.

## FR-006 Studio

Route `/development`

Observed controls: `distr/gui/web/templates/workflows/studio.html`

This draft shows 0 of 0 recorded fields and 2 of 3 recorded actions. Review the remaining controls in the cited sources.

- AC-006.1: Given the intended actor and access rules are confirmed, when `/development` is opened within those rules, then the Studio experience is available without a server error.
- AC-006.2: Given the Studio page, when the user activates `Stop`, then the expected navigation or submit action runs.
- AC-006.3: Given the Studio page, when the user activates `Conversation`, then the expected navigation or submit action runs.

## FR-007 Studio

Route `/development/:development_path`

Observed controls: `distr/gui/web/templates/workflows/studio.html`

This draft shows 0 of 0 recorded fields and 2 of 3 recorded actions. Review the remaining controls in the cited sources.

- AC-007.1: Given the intended actor and access rules are confirmed, when `/development/:development_path` is opened within those rules, then the Studio experience is available without a server error.
- AC-007.2: Given the Studio page, when the user activates `Stop`, then the expected navigation or submit action runs.
- AC-007.3: Given the Studio page, when the user activates `Conversation`, then the expected navigation or submit action runs.

## FR-009 Docs

Route `/docs`

Observed controls: `distr/gui/web/templates/docs/docs.html`

- AC-009.1: Given the intended actor and access rules are confirmed, when `/docs` is opened within those rules, then the Docs experience is available without a server error.
- AC-009.2: Given the Docs page, when the user activates `Send Request`, then the expected navigation or submit action runs.

## FR-010 Settings

Route `/settings`

Observed controls: `distr/gui/web/templates/settings/settings.html`

This draft shows 0 of 0 recorded fields and 2 of 3 recorded actions. Review the remaining controls in the cited sources.

- AC-010.1: Given the intended actor and access rules are confirmed, when `/settings` is opened within those rules, then the Settings experience is available without a server error.
- AC-010.2: Given the Settings page, when the user activates `Update and restart`, then the expected navigation or submit action runs.
- AC-010.3: Given the Settings page, when the user activates `Reload`, then the expected navigation or submit action runs.

## FR-011 Skills

Route `/skills`

Observed controls: `distr/gui/web/templates/skills/skills.html`

This draft shows 2 of 2 recorded fields and 2 of 3 recorded actions. Review the remaining controls in the cited sources.

- AC-011.1: Given the intended actor and access rules are confirmed, when `/skills` is opened within those rules, then the Skills experience is available without a server error.
- AC-011.2: Given the Skills form, when the user provides a valid `Search by name, tag, or description…`, then the value is accepted by the page.
- AC-011.3: Given the Skills form, when the user provides a valid `E.g. my custom auditor`, then the value is accepted by the page.
- AC-011.4: Given the Skills form contains an invalid value, when the field loses focus or the form is submitted, then an inline error appears beside the field and the user's input remains.
- AC-011.5: Given the Skills form has unsaved changes, when the user closes it or navigates away, then an unsaved-changes warning appears and the form remains open until the user explicitly saves or discards.
- AC-011.6: Given create and edit are available for Skills, when either action opens, then both use the same form component and the container follows the global `ui-ux-principles` skill's Fixed CRUD flow.
- AC-011.7: Given the Skills form is presented in a modal, when it opens and closes, then focus is trapped while open and returns to the triggering element on close, with no stacked modal.
- AC-011.8: Given a Skills save succeeds, when the form closes, then the user returns to the originating view with the changed record visible and briefly highlighted.
- AC-011.9: Given the Skills page, when the user activates `Previous`, then the expected navigation or submit action runs.
- AC-011.10: Given the Skills page, when the user activates `Next`, then the expected navigation or submit action runs.

## FR-012 Snippets

Route `/snippets`

Observed controls: `distr/gui/web/templates/snippets/snippets.html`

- AC-012.1: Given the intended actor and access rules are confirmed, when `/snippets` is opened within those rules, then the Snippets experience is available without a server error.
- AC-012.2: Given the Snippets page, when the user activates `+ Add Snippet`, then the expected navigation or submit action runs.

## FR-013 Studio

Route `/workflows`

Observed controls: `distr/gui/web/templates/workflows/studio.html`

This draft shows 0 of 0 recorded fields and 2 of 3 recorded actions. Review the remaining controls in the cited sources.

- AC-013.1: Given the intended actor and access rules are confirmed, when `/workflows` is opened within those rules, then the Studio experience is available without a server error.
- AC-013.2: Given the Studio page, when the user activates `Stop`, then the expected navigation or submit action runs.
- AC-013.3: Given the Studio page, when the user activates `Conversation`, then the expected navigation or submit action runs.

## FR-003 Root

Route `/board`

No form fields or actions were observed for this route.

- AC-003.1: Given the intended actor and access rules are confirmed, when `/board` is opened within those rules, then the Root experience is available without a server error.

## FR-004 Test page

Route `/board/test`

No form fields or actions were observed for this route.

- AC-004.1: Given the intended actor and access rules are confirmed, when `/board/test` is opened within those rules, then the Test page experience is available without a server error.

## FR-008 Diagram

Route `/diagram`

No form fields or actions were observed for this route.

- AC-008.1: Given the intended actor and access rules are confirmed, when `/diagram` is opened within those rules, then the Diagram experience is available without a server error.

## Discovery scope

Draft from source discovery. This draft covers 13 of 13 routes included in the scan. These observations need product review before approval.

## Global UX and UI acceptance gate

Interface source of truth: global `ui-ux-principles` skill > `UX Principles` and `UI Principles`.
Completion source of truth: global `completion-protocol` skill.

Every user-facing screen must include all applicable Given / When / Then criteria from the canonical FRAC template and pass the global Pre-ship Check. The feature is incomplete until they pass.
Every affected surface must appear in the completion coverage ledger with fresh evidence or an explicitly approved exclusion. Negative-space checks and complete end-to-end journeys are mandatory before a complete verdict.

- UI-AC-001: Given the feature includes an entity list on desktop, when the list loads, then a table provides search, filters, sorting, pagination, and relevant bulk actions.
- UI-AC-002: Given the feature includes an entity list on mobile, when the mobile breakpoint is reached, then the table becomes cards without losing actions or state.
- UI-AC-003: Given the feature includes create and edit, when either action opens, then both use the same form component with record-specific initial values.
- UI-AC-004: Given a form has five or fewer fields and no nested data, when it opens, then it uses a modal.
- UI-AC-005: Given a form has more than five fields without complex related data, when it opens, then it uses a page or side drawer, and a chosen drawer becomes a full-screen sheet on mobile.
- UI-AC-006: Given a record has tabs, nested items, or related lists, when it opens for editing, then it uses a full page.
- UI-AC-007: Given an entity list is empty, when it loads, then it explains what belongs there and offers the single primary action.
- UI-AC-008: Given a list or record is loading, when data is pending, then skeletons preserve the page layout.
- UI-AC-009: Given a list or record fails to load, when the error appears, then it remains visible with a retry action.
- UI-AC-010: Given filters, sort, page, or the open record changes, when the URL is copied or refreshed, then the same state is restored.
- UI-AC-011: Given a save succeeds, when the form closes, then the user returns to the originating view with the changed record visible and briefly highlighted.
- UI-AC-012: Given a reversible single-record delete succeeds, when feedback appears, then the record is soft deleted and an automatically disappearing Undo toast is available.
- UI-AC-013: Given an irreversible or bulk delete is initiated, when confirmation appears, then it names the consequence and destructive styling is used.
- UI-AC-014: Given a destructive action is at scale, when the typed record name does not match, then execution remains blocked.
- UI-AC-015: Given the feature includes a modal, when it opens, then it was user-triggered for a focused short task rather than information that can live on the page, and no second modal can open from it.
- UI-AC-016: Given the page first loads, when no user action has occurred, then no popup or modal opens.
- UI-AC-017: Given a modal has no unsaved changes, when Escape is pressed or the user clicks outside, then it closes.
- UI-AC-018: Given a modal has unsaved changes, when Escape is pressed or the user clicks outside, then a warning appears and the modal remains open.
- UI-AC-019: Given a modal is open, when the user navigates by keyboard, then focus stays inside it.
- UI-AC-020: Given a modal closes, when focus is restored, then it returns to the triggering element.
- UI-AC-021: Given a modal presents actions, when it renders, then Cancel is on the left, a specific primary verb is on the right, and labels such as OK and Yes are absent.
- UI-AC-022: Given an action succeeds, when feedback appears, then it is an automatically disappearing success toast.
- UI-AC-023: Given an error occurs, when feedback appears, then it remains visible until dismissed or fixed and browser alert and confirm dialogs are absent.
- UI-AC-024: Given a page renders, when its header is visible, then it shows the title and at most one primary action in the top right.
- UI-AC-025: Given a view is styled, when its computed values are inspected, then spacing, color, type, and radius use design tokens.
- UI-AC-026: Given permissions are evaluated, when the view renders, then unauthorized actions are hidden and temporarily unavailable actions are disabled with an explanatory tooltip.
- UI-AC-027: Given a table contains numbers, currency, dates, or times, when cells render, then numbers and currency are right-aligned and dates and times use the application format.
- UI-AC-028: Given a keyboard-only user traverses the view, when controls receive focus, then every labelled control is reachable, focus is visible, and contrast meets WCAG AA.
- UI-AC-029: Given the same action is repeated from the same state, when it completes, then it produces the same result in the same place without surprise navigation or layout shift.
- UI-AC-030: Given a screen is defined, when its purpose is reviewed, then it performs one job and does not merge list, create, edit, and detail views.
- UI-AC-031: Given a CRUD screen is implemented, when its controls are inspected, then forms are not embedded in lists and edit-in-place or expanding-row forms are absent unless explicitly required.
- UI-AC-032: Given a user completes an action, when the result appears, then location, available actions, and outcome feedback are clear.
- UI-AC-033: Given a task can be completed safely in fewer steps, when the flow is reviewed, then unnecessary clicks are removed.
- UI-AC-034: Given a tab, page, or modal title is visible, when its content renders, then the same label is not repeated in headings, breadcrumbs, cards, body copy, or button text.
- UI-AC-035: Given information and actions render in a view, when the screen is inspected, then counts, summaries, subtitles, and primary actions are not duplicated.
- UI-AC-036: Given a screen is complete, when every visual element is reviewed, then generic heroes, gratuitous icons, gradient cards, stock illustrations, emoji, and welcome copy are absent unless explicitly required.
- UI-AC-037: Given content is grouped, when containment is inspected, then it uses one wrapper level unless another is structurally necessary.
- UI-AC-038: Given labels and supporting text render, when copy is reviewed, then it is short and functional without placeholder marketing or repeated helper text.
- UI-AC-039: Given the requirements do not request analytics, when the view renders, then unsolicited dashboards, statistics widgets, and charts are absent.
- UI-AC-040: Given whitespace is visible, when spacing is inspected, then it comes from design tokens rather than accumulated padding.
- UI-AC-041: Given the screen is ready to ship, when the global Pre-ship Check is run, then every yes answer is fixed before completion.
- COMPLETE-AC-001: Given the requested outcome spans multiple surfaces, states, data sources, or journeys, when planning finishes, then every reasonably affected item appears in the scope inventory rather than only the examples named in the request.
- COMPLETE-AC-002: Given implementation is ready for review, when coverage is reconciled, then every inventory item is verified with fresh evidence or explicitly excluded with user approval and a reason.
- COMPLETE-AC-003: Given review begins, when the negative-space audit runs, then it searches for omitted routes, records, states, content sources, integrations, outputs, and legacy behavior relevant to the requested outcome.
- COMPLETE-AC-004: Given the feature crosses a user or system boundary, when end-to-end verification runs, then the complete journey passes across every affected boundary rather than only isolated components.
- COMPLETE-AC-005: Given any inventory item is blocked, unverified, or excluded without approval, when completion is evaluated, then the manifest verdict is incomplete and names the remaining work.
