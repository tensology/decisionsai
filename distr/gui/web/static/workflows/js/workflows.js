/**
 * Workflows UI — ticket queue, run visibility, and execution rules.
 * Internal steps still exist in the engine, but the main UI treats them as orchestration detail.
 */
(function () {
    var API = "/api";
    var currentWorkflowId = null;
    var currentWorkflow = null;
    var expandedStepId = null;
    var pollTimer = null;
    var executionSessionPollTimer = null;
    var lastKnownVersion = null;
    var versionPollTimer = null;
    var ws = null;
    var wsReconnectTimer = null;
    var wsReconnectDelay = 5000;
    var wsConnectFailedLogged = false;
    var workflowWsRefreshTimer = null;
    var workflowWsRefreshInFlight = false;
    var workflowWsRefreshQueued = false;
    var workflowWsListRefreshedAt = 0;
    var activeRunsScope = "all";
    var workflowRunsSubtab = "active";
    var workflowMemoryRunId = null;
    var latestActiveRuns = [];
    var latestWorkflowRunHistoryAll = [];
    var workflowRunsFilterTicketId = null;
    var workflowRunsSeenByWorkflowId = {};
    var latestWorkflowExecutionSessions = [];
    var workflowCliInspectorOpen = true;
    var workflowCliInspectorTab = "step-models";
    var workflowStepModelsCalloutVisible = true;
    var workflowBoardPaneCollapsed = false;
    var loopFeedRunId = null;
    var latestLoopFeedItems = [];
    var loopFeedScrollPinned = true;
    var shouldRestoreDetailTabOnce = true;
    var wfContextMenuEl = null;
    var wfContextMenuId = null;
    var wfQueueMetricMenuEl = null;
    var wfQueueMetricMenuState = null;
    var workflowRuntimeStateById = {};
    var workflowBoardOptions = [];
    var workflowBoardSelectionExplicit = false;
    var workflowDatabaseBoards = [];
    var workflowBoardLoadToken = 0;
    var workflowBoardRenderState = { data: null, selected: null };
    var workflowBoardTicketByKey = {};
    var workflowTicketUi = null;
    var workflowLinkable = { projects: [], workflows: [] };
    var workflowQueueTickets = [];
    var workflowActionsCatalog = [];
    var workflowActionsCatalogLoaded = false;
    var workflowQueueDragTicketId = null;
    var workflowBoardDragPayload = null;
    var workflowBoardDragGhostEl = null;
    var workflowBoardDragState = null;
    var workflowBoardMouseDragBound = false;
    var workflowDropDocumentBound = false;
    var workflowDropZoneHoverDepth = 0;
    var workflowLastDragPoint = null;
    var workflowPendingTicketLinks = {};
    var workflowLinkedExternalTicketKeys = {};
    var workflowLinkedLocalTicketKeys = {};
    var workflowLocalTicketSourceKeys = {};
    var selectedWorkflowQueueTicketId = null;
    var workflowTicketPendingRunStartedAt = {};
    var workflowTicketTimerInterval = null;
    var workflowTabRunTimerInterval = null;
    var workflowTabDragId = null;
    var workflowActiveTicketIdsSnapshot = [];
    var workflowTicketModalState = null;
    var workflowTicketModalDetailsHeight = 0;
    var expandedWorkflowExecutionSessionId = null;
    var WORKFLOW_LOOP_MAX_STEPS = 14;
    // The execution timeline is the useful default. The ring remains available
    // as a workflow-design overview, but it does not carry enough evidence to
    // explain a live run by itself.
    var workflowLoopViewMode = "list";
    var workflowRingViewPromise = null;
    var workflowWorkspaceMemoryLoadedFor = null;
    var pendingUiTasteFeedback = null;
    var LOOP_STEP_TOOL_OPTIONS = [
        { id: "agent", label: "Agent", emoji: "◎" },
        { id: "playwright", label: "Playwright", emoji: "🎭" },
        { id: "browser_use", label: "Browser use", emoji: "🌐" },
        { id: "computer_use", label: "Computer use", emoji: "🖥️" },
        { id: "cli", label: "CLI", emoji: "🔑" },
        { id: "python", label: "Python", emoji: "Py" },
        { id: "shell", label: "Shell", emoji: "$" },
        { id: "http", label: "HTTP", emoji: "↗" },
        { id: "macro", label: "Macro", emoji: "▶" },
        { id: "ytdlp", label: "yt-dlp", emoji: "↓" }
    ];
    var WHATSAPP_ICON_SVG = '<svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12.04 2C6.58 2 2.13 6.45 2.13 11.91c0 1.75.46 3.45 1.32 4.95L2 22l5.27-1.38a9.9 9.9 0 0 0 4.77 1.21h.01c5.46 0 9.91-4.45 9.91-9.91C21.96 6.45 17.51 2 12.04 2Zm0 18.16h-.01a8.2 8.2 0 0 1-4.18-1.14l-.3-.18-3.12.82.83-3.04-.2-.31a8.2 8.2 0 0 1-1.26-4.39c0-4.54 3.7-8.24 8.25-8.24 2.2 0 4.27.86 5.82 2.42a8.2 8.2 0 0 1 2.42 5.83c0 4.54-3.7 8.23-8.25 8.23Zm4.52-6.17c-.25-.12-1.47-.72-1.7-.81-.23-.08-.39-.12-.56.13-.16.24-.64.8-.78.96-.14.16-.29.18-.54.06-.25-.13-1.04-.38-1.99-1.22-.74-.66-1.23-1.47-1.38-1.72-.14-.25-.02-.38.11-.5.11-.11.25-.29.37-.43.12-.15.16-.25.25-.41.08-.17.04-.31-.02-.43-.06-.13-.56-1.35-.77-1.85-.2-.49-.41-.42-.56-.43h-.48c-.16 0-.43.06-.65.31-.23.25-.86.84-.86 2.04 0 1.2.88 2.37 1 2.53.12.17 1.73 2.64 4.18 3.7.58.25 1.04.4 1.39.51.58.18 1.11.16 1.53.1.47-.07 1.47-.6 1.68-1.18.21-.58.21-1.08.14-1.18-.06-.1-.22-.16-.47-.28Z"/></svg>';
    var DEFAULT_RUN_SETTINGS = {
        execution_mode: "sequential",
        concurrency_scope: "project",
        max_parallel_tickets: 3,
        branch_per_ticket: true,
        auto_route_models: true,
        free_only: false,
        prefer_local: true
    };

    // Inline SVG icons (14x14, currentColor)
    var SVG_PLAY = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="5 3 19 12 5 21 5 3"/></svg>';
    var SVG_LOOP = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7.5 8.5c-2.2 0-4 1.6-4 3.5s1.8 3.5 4 3.5c4 0 5-7 9-7 2.2 0 4 1.6 4 3.5s-1.8 3.5-4 3.5c-4 0-5-7-9-7z"/></svg>';
    var SVG_FORWARD = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 19 22 12 13 5 13 19"/><polygon points="2 19 11 12 2 5 2 19"/></svg>';
    var SVG_CANCEL = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="4.5" stroke-linecap="round" stroke-linejoin="round"><path d="M6 6l12 12M18 6L6 18"/></svg>';
       var SVG_STOP = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="2"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>';
    var SVG_TRASH = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg>';
    var SVG_ORCHESTRATOR_BOT = '<svg class="wf-loop-ring-center-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 8V5"/><path d="M8 5h8"/><rect x="5" y="8" width="14" height="11" rx="2"/><circle cx="9.5" cy="13" r="1"/><circle cx="14.5" cy="13" r="1"/><path d="M9 16.5h6"/></svg>';


    var _wfCliChosenModels = [];

    // ── Shared context bridge for extracted workflow UI modules ──
    var _wfSharedCtx = {
        get API() { return API; }, set API(v) { API = v; },
        get DEFAULT_RUN_SETTINGS() { return DEFAULT_RUN_SETTINGS; }, set DEFAULT_RUN_SETTINGS(v) { DEFAULT_RUN_SETTINGS = v; },
        get LOOP_STEP_TOOL_OPTIONS() { return LOOP_STEP_TOOL_OPTIONS; }, set LOOP_STEP_TOOL_OPTIONS(v) { LOOP_STEP_TOOL_OPTIONS = v; },
        get SVG_CANCEL() { return SVG_CANCEL; }, set SVG_CANCEL(v) { SVG_CANCEL = v; },
        get SVG_FORWARD() { return SVG_FORWARD; }, set SVG_FORWARD(v) { SVG_FORWARD = v; },
        get SVG_LOOP() { return SVG_LOOP; }, set SVG_LOOP(v) { SVG_LOOP = v; },
        get SVG_ORCHESTRATOR_BOT() { return SVG_ORCHESTRATOR_BOT; }, set SVG_ORCHESTRATOR_BOT(v) { SVG_ORCHESTRATOR_BOT = v; },
        get SVG_PLAY() { return SVG_PLAY; }, set SVG_PLAY(v) { SVG_PLAY = v; },
        get SVG_TRASH() { return SVG_TRASH; }, set SVG_TRASH(v) { SVG_TRASH = v; },
        get WORKFLOW_LOOP_MAX_STEPS() { return WORKFLOW_LOOP_MAX_STEPS; }, set WORKFLOW_LOOP_MAX_STEPS(v) { WORKFLOW_LOOP_MAX_STEPS = v; },
        get _wfCliChosenModels() { return _wfCliChosenModels; }, set _wfCliChosenModels(v) { _wfCliChosenModels = v; },
        get activeRunsScope() { return activeRunsScope; }, set activeRunsScope(v) { activeRunsScope = v; },
        get currentWorkflow() { return currentWorkflow; }, set currentWorkflow(v) { currentWorkflow = v; },
        get currentWorkflowId() { return currentWorkflowId; }, set currentWorkflowId(v) { currentWorkflowId = v; },
        get executionSessionPollTimer() { return executionSessionPollTimer; }, set executionSessionPollTimer(v) { executionSessionPollTimer = v; },
        get expandedStepId() { return expandedStepId; }, set expandedStepId(v) { expandedStepId = v; },
        get expandedWorkflowExecutionSessionId() { return expandedWorkflowExecutionSessionId; }, set expandedWorkflowExecutionSessionId(v) { expandedWorkflowExecutionSessionId = v; },
        get lastKnownVersion() { return lastKnownVersion; }, set lastKnownVersion(v) { lastKnownVersion = v; },
        get latestActiveRuns() { return latestActiveRuns; }, set latestActiveRuns(v) { latestActiveRuns = v; },
        get latestLoopFeedItems() { return latestLoopFeedItems; }, set latestLoopFeedItems(v) { latestLoopFeedItems = v; },
        get latestWorkflowExecutionSessions() { return latestWorkflowExecutionSessions; }, set latestWorkflowExecutionSessions(v) { latestWorkflowExecutionSessions = v; },
        get latestWorkflowRunHistoryAll() { return latestWorkflowRunHistoryAll; }, set latestWorkflowRunHistoryAll(v) { latestWorkflowRunHistoryAll = v; },
        get loopFeedRunId() { return loopFeedRunId; }, set loopFeedRunId(v) { loopFeedRunId = v; },
        get loopFeedScrollPinned() { return loopFeedScrollPinned; }, set loopFeedScrollPinned(v) { loopFeedScrollPinned = v; },
        get pendingUiTasteFeedback() { return pendingUiTasteFeedback; }, set pendingUiTasteFeedback(v) { pendingUiTasteFeedback = v; },
        get pollTimer() { return pollTimer; }, set pollTimer(v) { pollTimer = v; },
        get selectedWorkflowQueueTicketId() { return selectedWorkflowQueueTicketId; }, set selectedWorkflowQueueTicketId(v) { selectedWorkflowQueueTicketId = v; },
        get shouldRestoreDetailTabOnce() { return shouldRestoreDetailTabOnce; }, set shouldRestoreDetailTabOnce(v) { shouldRestoreDetailTabOnce = v; },
        get versionPollTimer() { return versionPollTimer; }, set versionPollTimer(v) { versionPollTimer = v; },
        get wfContextMenuEl() { return wfContextMenuEl; }, set wfContextMenuEl(v) { wfContextMenuEl = v; },
        get wfContextMenuId() { return wfContextMenuId; }, set wfContextMenuId(v) { wfContextMenuId = v; },
        get wfQueueMetricMenuEl() { return wfQueueMetricMenuEl; }, set wfQueueMetricMenuEl(v) { wfQueueMetricMenuEl = v; },
        get wfQueueMetricMenuState() { return wfQueueMetricMenuState; }, set wfQueueMetricMenuState(v) { wfQueueMetricMenuState = v; },
        get workflowActionsCatalog() { return workflowActionsCatalog; }, set workflowActionsCatalog(v) { workflowActionsCatalog = v; },
        get workflowActionsCatalogLoaded() { return workflowActionsCatalogLoaded; }, set workflowActionsCatalogLoaded(v) { workflowActionsCatalogLoaded = v; },
        get workflowActiveTicketIdsSnapshot() { return workflowActiveTicketIdsSnapshot; }, set workflowActiveTicketIdsSnapshot(v) { workflowActiveTicketIdsSnapshot = v; },
        get workflowBoardDragGhostEl() { return workflowBoardDragGhostEl; }, set workflowBoardDragGhostEl(v) { workflowBoardDragGhostEl = v; },
        get workflowBoardDragPayload() { return workflowBoardDragPayload; }, set workflowBoardDragPayload(v) { workflowBoardDragPayload = v; },
        get workflowBoardDragState() { return workflowBoardDragState; }, set workflowBoardDragState(v) { workflowBoardDragState = v; },
        get workflowBoardLoadToken() { return workflowBoardLoadToken; }, set workflowBoardLoadToken(v) { workflowBoardLoadToken = v; },
        get workflowBoardMouseDragBound() { return workflowBoardMouseDragBound; }, set workflowBoardMouseDragBound(v) { workflowBoardMouseDragBound = v; },
        get workflowBoardOptions() { return workflowBoardOptions; }, set workflowBoardOptions(v) { workflowBoardOptions = v; },
        get workflowBoardPaneCollapsed() { return workflowBoardPaneCollapsed; }, set workflowBoardPaneCollapsed(v) { workflowBoardPaneCollapsed = v; },
        get workflowBoardRenderState() { return workflowBoardRenderState; }, set workflowBoardRenderState(v) { workflowBoardRenderState = v; },
        get workflowBoardSelectionExplicit() { return workflowBoardSelectionExplicit; }, set workflowBoardSelectionExplicit(v) { workflowBoardSelectionExplicit = v; },
        get workflowBoardTicketByKey() { return workflowBoardTicketByKey; }, set workflowBoardTicketByKey(v) { workflowBoardTicketByKey = v; },
        get workflowCliInspectorOpen() { return workflowCliInspectorOpen; }, set workflowCliInspectorOpen(v) { workflowCliInspectorOpen = v; },
        get workflowCliInspectorTab() { return workflowCliInspectorTab; }, set workflowCliInspectorTab(v) { workflowCliInspectorTab = v; },
        get workflowDatabaseBoards() { return workflowDatabaseBoards; }, set workflowDatabaseBoards(v) { workflowDatabaseBoards = v; },
        get workflowDropDocumentBound() { return workflowDropDocumentBound; }, set workflowDropDocumentBound(v) { workflowDropDocumentBound = v; },
        get workflowDropZoneHoverDepth() { return workflowDropZoneHoverDepth; }, set workflowDropZoneHoverDepth(v) { workflowDropZoneHoverDepth = v; },
        get workflowLastDragPoint() { return workflowLastDragPoint; }, set workflowLastDragPoint(v) { workflowLastDragPoint = v; },
        get workflowLinkable() { return workflowLinkable; }, set workflowLinkable(v) { workflowLinkable = v; },
        get workflowLinkedExternalTicketKeys() { return workflowLinkedExternalTicketKeys; }, set workflowLinkedExternalTicketKeys(v) { workflowLinkedExternalTicketKeys = v; },
        get workflowLinkedLocalTicketKeys() { return workflowLinkedLocalTicketKeys; }, set workflowLinkedLocalTicketKeys(v) { workflowLinkedLocalTicketKeys = v; },
        get workflowLocalTicketSourceKeys() { return workflowLocalTicketSourceKeys; }, set workflowLocalTicketSourceKeys(v) { workflowLocalTicketSourceKeys = v; },
        get workflowLoopViewMode() { return workflowLoopViewMode; }, set workflowLoopViewMode(v) { workflowLoopViewMode = v; },
        get workflowMemoryRunId() { return workflowMemoryRunId; }, set workflowMemoryRunId(v) { workflowMemoryRunId = v; },
        get workflowPendingTicketLinks() { return workflowPendingTicketLinks; }, set workflowPendingTicketLinks(v) { workflowPendingTicketLinks = v; },
        get workflowQueueDragTicketId() { return workflowQueueDragTicketId; }, set workflowQueueDragTicketId(v) { workflowQueueDragTicketId = v; },
        get workflowQueueTickets() { return workflowQueueTickets; }, set workflowQueueTickets(v) { workflowQueueTickets = v; },
        get workflowRingViewPromise() { return workflowRingViewPromise; }, set workflowRingViewPromise(v) { workflowRingViewPromise = v; },
        get workflowRunsFilterTicketId() { return workflowRunsFilterTicketId; }, set workflowRunsFilterTicketId(v) { workflowRunsFilterTicketId = v; },
        get workflowRunsSeenByWorkflowId() { return workflowRunsSeenByWorkflowId; }, set workflowRunsSeenByWorkflowId(v) { workflowRunsSeenByWorkflowId = v; },
        get workflowRunsSubtab() { return workflowRunsSubtab; }, set workflowRunsSubtab(v) { workflowRunsSubtab = v; },
        get workflowRuntimeStateById() { return workflowRuntimeStateById; }, set workflowRuntimeStateById(v) { workflowRuntimeStateById = v; },
        get workflowStepModelsCalloutVisible() { return workflowStepModelsCalloutVisible; }, set workflowStepModelsCalloutVisible(v) { workflowStepModelsCalloutVisible = v; },
        get workflowTabDragId() { return workflowTabDragId; }, set workflowTabDragId(v) { workflowTabDragId = v; },
        get workflowTabRunTimerInterval() { return workflowTabRunTimerInterval; }, set workflowTabRunTimerInterval(v) { workflowTabRunTimerInterval = v; },
        get workflowTicketModalDetailsHeight() { return workflowTicketModalDetailsHeight; }, set workflowTicketModalDetailsHeight(v) { workflowTicketModalDetailsHeight = v; },
        get workflowTicketModalState() { return workflowTicketModalState; }, set workflowTicketModalState(v) { workflowTicketModalState = v; },
        get workflowTicketPendingRunStartedAt() { return workflowTicketPendingRunStartedAt; }, set workflowTicketPendingRunStartedAt(v) { workflowTicketPendingRunStartedAt = v; },
        get workflowTicketTimerInterval() { return workflowTicketTimerInterval; }, set workflowTicketTimerInterval(v) { workflowTicketTimerInterval = v; },
        get workflowTicketUi() { return workflowTicketUi; }, set workflowTicketUi(v) { workflowTicketUi = v; },
        get workflowWorkspaceMemoryLoadedFor() { return workflowWorkspaceMemoryLoadedFor; }, set workflowWorkspaceMemoryLoadedFor(v) { workflowWorkspaceMemoryLoadedFor = v; },
        get workflowWsListRefreshedAt() { return workflowWsListRefreshedAt; }, set workflowWsListRefreshedAt(v) { workflowWsListRefreshedAt = v; },
        get workflowWsRefreshInFlight() { return workflowWsRefreshInFlight; }, set workflowWsRefreshInFlight(v) { workflowWsRefreshInFlight = v; },
        get workflowWsRefreshQueued() { return workflowWsRefreshQueued; }, set workflowWsRefreshQueued(v) { workflowWsRefreshQueued = v; },
        get workflowWsRefreshTimer() { return workflowWsRefreshTimer; }, set workflowWsRefreshTimer(v) { workflowWsRefreshTimer = v; },
        get ws() { return ws; }, set ws(v) { ws = v; },
        get wsConnectFailedLogged() { return wsConnectFailedLogged; }, set wsConnectFailedLogged(v) { wsConnectFailedLogged = v; },
        get wsReconnectDelay() { return wsReconnectDelay; }, set wsReconnectDelay(v) { wsReconnectDelay = v; },
        get wsReconnectTimer() { return wsReconnectTimer; }, set wsReconnectTimer(v) { wsReconnectTimer = v; },
        activeRunByTicketId: function () { return activeRunByTicketId.apply(null, arguments); },
        api: function () { return api.apply(null, arguments); },
        bindApprovalDecisionButtons: function () { return bindApprovalDecisionButtons.apply(null, arguments); },
        bindWorkflowExecRoutingControls: function () { return bindWorkflowExecRoutingControls.apply(null, arguments); },
        closeLoopStepModal: function () { return closeLoopStepModal.apply(null, arguments); },
        collectRunSettings: function () { return collectRunSettings.apply(null, arguments); },
        collectWorkflowExecRouting: function () { return collectWorkflowExecRouting.apply(null, arguments); },
        confirmDeleteStep: function () { return confirmDeleteStep.apply(null, arguments); },
        continueWorkflowRun: function () { return continueWorkflowRun.apply(null, arguments); },
        currentWorkflowActiveRun: function () { return currentWorkflowActiveRun.apply(null, arguments); },
        currentWorkflowBoardOption: function () { return currentWorkflowBoardOption.apply(null, arguments); },
        esc: function () { return esc.apply(null, arguments); },
        filterRunsForSelectedTicket: function () { return filterRunsForSelectedTicket.apply(null, arguments); },
        formatElapsed: function () { return formatElapsed.apply(null, arguments); },
        getSelectedBoardLocalId: function () { return getSelectedBoardLocalId.apply(null, arguments); },
        hydrateActionSelect: function () { return hydrateActionSelect.apply(null, arguments); },
        loadActiveRuns: function () { return loadActiveRuns.apply(null, arguments); },
        loadDetail: function () { return loadDetail.apply(null, arguments); },
        loadList: function () { return loadList.apply(null, arguments); },
        loadOrchestratorTimeline: function () { return loadOrchestratorTimeline.apply(null, arguments); },
        loadStepCliModels: function () { return loadStepCliModels.apply(null, arguments); },
        loadWorkflowBoardTickets: function () { return loadWorkflowBoardTickets.apply(null, arguments); },
        loadWorkflowExecutionSessions: function () { return loadWorkflowExecutionSessions.apply(null, arguments); },
        loadWorkflowSteeringMemory: function () { return loadWorkflowSteeringMemory.apply(null, arguments); },
        loadWorkflowTicketQueue: function () { return loadWorkflowTicketQueue.apply(null, arguments); },
        loopStepStatusLabel: function () { return loopStepStatusLabel.apply(null, arguments); },
        markStepAsRunningLocally: function () { return markStepAsRunningLocally.apply(null, arguments); },
        normalizeStepConfig: function () { return normalizeStepConfig.apply(null, arguments); },
        normalizedRunSettings: function () { return normalizedRunSettings.apply(null, arguments); },
        openIdeHandoffModal: function () { return openIdeHandoffModal.apply(null, arguments); },
        populateCliModelSelect: function () { return populateCliModelSelect.apply(null, arguments); },
        populateWorkflowExecRouting: function () { return populateWorkflowExecRouting.apply(null, arguments); },
        projectNameById: function () { return projectNameById.apply(null, arguments); },
        providerForCliModelBackend: function () { return providerForCliModelBackend.apply(null, arguments); },
        refreshWorkflowCliTabIfVisible: function () { return refreshWorkflowCliTabIfVisible.apply(null, arguments); },
        refreshWorkflowConfigPanel: function () { return refreshWorkflowConfigPanel.apply(null, arguments); },
        renderApprovalDecisionCard: function () { return renderApprovalDecisionCard.apply(null, arguments); },
        renderBlueprintAdherencePanel: function () { return renderBlueprintAdherencePanel.apply(null, arguments); },
        renderLoopRunTicketContext: function () { return renderLoopRunTicketContext.apply(null, arguments); },
        renderRunPacketEvidence: function () { return renderRunPacketEvidence.apply(null, arguments); },
        renderSteps: function () { return renderSteps.apply(null, arguments); },
        renderWorkflowBoardTimeTotal: function () { return renderWorkflowBoardTimeTotal.apply(null, arguments); },
        renderWorkflowTickets: function () { return renderWorkflowTickets.apply(null, arguments); },
        runMetaText: function () { return runMetaText.apply(null, arguments); },
        saveWorkflowExecRouting: function () { return saveWorkflowExecRouting.apply(null, arguments); },
        saveWorkflowRunSettings: function () { return saveWorkflowRunSettings.apply(null, arguments); },
        selectedCliModelProvider: function () { return selectedCliModelProvider.apply(null, arguments); },
        shouldSuppressCancelledText: function () { return shouldSuppressCancelledText.apply(null, arguments); },
        showConfirmModal: function () { return showConfirmModal.apply(null, arguments); },
        showInputModal: function () { return showInputModal.apply(null, arguments); },
        snack: function () { return snack.apply(null, arguments); },
        startPolling: function () { return startPolling.apply(null, arguments); },
        startWorkflowTicketGroup: function () { return startWorkflowTicketGroup.apply(null, arguments); },
        startWorkflowTicketRun: function () { return startWorkflowTicketRun.apply(null, arguments); },
        stopPolling: function () { return stopPolling.apply(null, arguments); },
        switchRunsSubtab: function () { return switchRunsSubtab.apply(null, arguments); },
        switchTab: function () { return switchTab.apply(null, arguments); },
        updateDecisionActionSummary: function () { return updateDecisionActionSummary.apply(null, arguments); },
        updateWorkflowExecBackendSelects: function () { return updateWorkflowExecBackendSelects.apply(null, arguments); },
        workflowCleanStringList: function () { return workflowCleanStringList.apply(null, arguments); },
        workflowCliChosenModelKey: function () { return workflowCliChosenModelKey.apply(null, arguments); },
        workflowCliNormalizeChosenModels: function () { return workflowCliNormalizeChosenModels.apply(null, arguments); },
        workflowErrorText: function () { return workflowErrorText.apply(null, arguments); },
        workflowExecBackendIsIde: function () { return workflowExecBackendIsIde.apply(null, arguments); },
        workflowExecRouteHtml: function () { return workflowExecRouteHtml.apply(null, arguments); },
        workflowExecRouteLevels: function () { return workflowExecRouteLevels.apply(null, arguments); },
        workflowFeedbackText: function () { return workflowFeedbackText.apply(null, arguments); },
        workflowHasActiveRuns: function () { return workflowHasActiveRuns.apply(null, arguments); },
        workflowQueueTicketById: function () { return workflowQueueTicketById.apply(null, arguments); },
        workflowStepBackendOptionsHtml: function () { return workflowStepBackendOptionsHtml.apply(null, arguments); }
    };
    var _inst__wfCliPanel = null;
    function _wfCliPanel() {
        if (!_inst__wfCliPanel) _inst__wfCliPanel = window.DecisionsWorkflowCliPanel.create(_wfSharedCtx);
        return _inst__wfCliPanel;
    }
    var _inst__wfWhatsappModal = null;
    function _wfWhatsappModal() {
        if (!_inst__wfWhatsappModal) _inst__wfWhatsappModal = window.DecisionsWorkflowWhatsappModal.create(_wfSharedCtx);
        return _inst__wfWhatsappModal;
    }
    var _inst__wfRouteCards = null;
    function _wfRouteCards() {
        if (!_inst__wfRouteCards) _inst__wfRouteCards = window.DecisionsWorkflowRouteCards.create(_wfSharedCtx);
        return _inst__wfRouteCards;
    }
    var _inst__wfRunPreview = null;
    function _wfRunPreview() {
        if (!_inst__wfRunPreview) _inst__wfRunPreview = window.DecisionsWorkflowRunPreview.create(_wfSharedCtx);
        return _inst__wfRunPreview;
    }
    var _inst__wfLoopEditor = null;
    function _wfLoopEditor() {
        if (!_inst__wfLoopEditor) _inst__wfLoopEditor = window.DecisionsWorkflowLoopEditor.create(_wfSharedCtx);
        return _inst__wfLoopEditor;
    }
    var _inst__wfStepForm = null;
    function _wfStepForm() {
        if (!_inst__wfStepForm) _inst__wfStepForm = window.DecisionsWorkflowStepForm.create(_wfSharedCtx);
        return _inst__wfStepForm;
    }
    var _inst__wfActivityFeed = null;
    function _wfActivityFeed() {
        if (!_inst__wfActivityFeed) _inst__wfActivityFeed = window.DecisionsWorkflowActivityFeed.create(_wfSharedCtx);
        return _inst__wfActivityFeed;
    }
    if (window.DecisionsWorkflowCliPanel) _wfCliPanel();

    function esc(s) {
        if (!s) return "";
        return String(s).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    }

    function renderApprovalDecisionCard(decision, opts) {
        if (!decision || typeof decision !== "object" || !decision.title) return "";
        opts = opts || {};
        var fields = [
            ["About to do", decision.about_to_do],
            ["Why it matters", decision.why_it_matters],
            ["What could go wrong", decision.what_could_go_wrong],
            ["If we stop", decision.fallback],
            ["Recommendation", decision.recommendation]
        ];
        var rows = fields.filter(function (f) { return f[1]; }).map(function (f) {
            return '<div class="mt-1 text-[11px]"><span class="text-gray-500">' + esc(f[0]) + ':</span> <span class="text-gray-200">' + esc(f[1]) + '</span></div>';
        }).join("");
        var hints = decision.reply_hints
            ? '<p class="mt-2 text-[11px] text-gray-400">' + esc(String(decision.reply_hints).replace(/\*\*/g, "")) + '</p>'
            : "";
        var actions = "";
        if (opts.showActions && opts.workflowId && opts.runId) {
            actions = '<div class="mt-2 flex flex-wrap gap-2">' +
                '<button type="button" class="wf-decision-approve px-2 py-1 rounded bg-green-600/80 text-white text-xs hover:bg-green-600" data-workflow-id="' + esc(opts.workflowId) + '" data-run-id="' + esc(opts.runId) + '">Yes, go ahead</button>' +
                '<button type="button" class="wf-decision-stop px-2 py-1 rounded border border-red-500/50 text-red-400 text-xs hover:bg-red-500/20" data-workflow-id="' + esc(opts.workflowId) + '" data-run-id="' + esc(opts.runId) + '">No, stop</button>' +
            '</div>';
        }
        return '<div class="rounded border border-sky-500/30 bg-sky-500/10 p-3">' +
            '<p class="text-xs text-sky-200 font-medium">' + esc(decision.title) + '</p>' +
            rows + hints + actions +
        '</div>';
    }

    function bindApprovalDecisionButtons(root) {
        if (!root) return;
        root.querySelectorAll(".wf-decision-approve").forEach(function (btn) {
            btn.addEventListener("click", function () {
                btn.disabled = true;
                continueWorkflowRun(btn.dataset.workflowId, btn.dataset.runId, { input: "yes, go ahead" })
                    .then(function (resp) {
                        snack(workflowFeedbackText(resp, "Run continued"));
                        loadActiveRuns();
                        if (currentWorkflowId) loadDetail(currentWorkflowId);
                    })
                    .catch(function (e) {
                        btn.disabled = false;
                        snack(workflowErrorText(e, "Failed to continue"), "error");
                    });
            });
        });
        root.querySelectorAll(".wf-decision-stop").forEach(function (btn) {
            btn.addEventListener("click", function () {
                cancelWorkflowRun(btn.dataset.workflowId, btn.dataset.runId, btn);
            });
        });
    }

    function normalizeStepConfig(step) {
        var config = step && step.config ? step.config : {};
        if (typeof config === "string") {
            try { config = JSON.parse(config); } catch (e) { config = {}; }
        }
        if (!config || typeof config !== "object" || Array.isArray(config)) return {};
        return Object.assign({}, config);
    }

    function boardSourceLabel(source) {
        source = (source || "database").toLowerCase();
        if (source === "database") return "Local";
        if (source === "trello") return "Trello";
        if (source === "jira") return "Jira";
        return source.charAt(0).toUpperCase() + source.slice(1);
    }

    function stripHtml(html) {
        if (!html) return "";
        if (typeof html === "object") {
            var parts = [];
            (function walk(node) {
                if (Array.isArray(node)) { node.forEach(walk); return; }
                if (typeof node === "object" && node !== null) {
                    if (node.type === "text") parts.push(node.text || "");
                    if (node.type === "hardBreak" || node.type === "paragraph") parts.push("\n");
                    if (node.content) walk(node.content);
                    if (Array.isArray(node.marks)) node.marks.forEach(walk);
                }
            })(html);
            return parts.join("").replace(/\n{3,}/g, "\n\n").trim();
        }
        var tmp = document.createElement("div");
        tmp.innerHTML = html;
        return (tmp.textContent || tmp.innerText || "").replace(/\s+/g, " ").trim();
    }

    function workflowApiFetch(path, opts) {
        opts = opts || {};
        var method = opts.method || "GET";
        var body = opts.body;
        if (typeof body === "string") {
            try { body = JSON.parse(body); } catch (e) { body = undefined; }
        }
        var apiPath = path.indexOf("/api") === 0 ? path.slice(4) : path;
        return api(method, apiPath, body);
    }

    function workflowListLaneExpandedStorageKey(selected) {
        if (!selected || selected.id == null) return null;
        var source = selected.source || "database";
        return "kb_list_lane_expanded_" + source + "_" + String(selected.id);
    }

    function workflowResolveDefaultListExpandedLaneId(lanes) {
        if (!lanes || !lanes.length) return null;
        var currentLane = lanes.filter(function (lane) {
            return String(lane.name || "").trim().toLowerCase() === "current";
        })[0];
        if (currentLane && currentLane.id != null) return String(currentLane.id);
        return lanes[0].id != null ? String(lanes[0].id) : null;
    }

    function getWorkflowListExpandedLaneId(lanes, selected) {
        var key = workflowListLaneExpandedStorageKey(selected);
        if (key) {
            try {
                var saved = localStorage.getItem(key);
                if (saved === "__none__") return null;
                if (saved && lanes.some(function (lane) { return String(lane.id) === String(saved); })) {
                    return String(saved);
                }
            } catch (e) {}
        }
        return workflowResolveDefaultListExpandedLaneId(lanes);
    }

    function saveWorkflowListExpandedLaneId(selected, laneId) {
        var key = workflowListLaneExpandedStorageKey(selected);
        if (!key) return;
        try {
            if (laneId == null || laneId === "") {
                localStorage.setItem(key, "__none__");
            } else {
                localStorage.setItem(key, String(laneId));
            }
        } catch (e) {}
    }

    function workflowListLaneChevronSvg() {
        return '<svg class="kb-ticket-list-chevron" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 18l6-6-6-6"/></svg>';
    }

    function setWorkflowListLaneExpanded(container, laneId) {
        if (!container) return;
        var expandedId = laneId != null && laneId !== "" ? String(laneId) : "";
        container.querySelectorAll(".kb-ticket-list-section").forEach(function (section) {
            var isExpanded = expandedId && String(section.dataset.laneId) === expandedId;
            section.classList.toggle("kb-ticket-list-section--expanded", isExpanded);
            var head = section.querySelector(".kb-ticket-list-section-head");
            var body = section.querySelector(".kb-ticket-list-section-body");
            if (head) head.setAttribute("aria-expanded", isExpanded ? "true" : "false");
            if (body) body.hidden = !isExpanded;
        });
        if (expandedId) {
            var active = container.querySelector('.kb-ticket-list-section[data-lane-id="' + expandedId + '"]');
            if (active) initWorkflowListRowMarquees(active);
        }
    }

    function bindWorkflowListLaneAccordion(container, lanes, selected) {
        container.querySelectorAll(".kb-ticket-list-section-head").forEach(function (head) {
            head.addEventListener("click", function () {
                var section = head.closest(".kb-ticket-list-section");
                if (!section) return;
                var laneId = section.dataset.laneId;
                if (!laneId) return;
                if (section.classList.contains("kb-ticket-list-section--expanded")) {
                    setWorkflowListLaneExpanded(container, null);
                    saveWorkflowListExpandedLaneId(selected, null);
                    return;
                }
                setWorkflowListLaneExpanded(container, laneId);
                saveWorkflowListExpandedLaneId(selected, laneId);
            });
        });
    }

    function initWorkflowListRowMarquees(rootEl) {
        var ticketUi = ensureWorkflowTicketUi();
        if (!ticketUi || !ticketUi.initListRowMarquee) return;
        (rootEl || document).querySelectorAll(".kb-ticket-list-section--expanded .kb-ticket-list-row").forEach(function (row) {
            ticketUi.initListRowMarquee(row);
        });
    }

    function workflowTabTitleHtml(name) {
        return '<span class="wf-workflow-tab-title-wrap"><span class="wf-workflow-tab-title">' + esc(name || "Untitled Workflow") + "</span></span>";
    }

    function scheduleWorkflowTabMarquees() {
        requestAnimationFrame(function () {
            requestAnimationFrame(initWorkflowTabMarquees);
        });
    }

    function initWorkflowTabMarquees(rootEl) {
        var root = rootEl && typeof rootEl.querySelectorAll === "function" ? rootEl : document;
        root.querySelectorAll(".wf-workflow-tab").forEach(function (tab) {
            if (tab.querySelector(".wf-workflow-tab-rename")) return;
            var wrap = tab.querySelector(".wf-workflow-tab-title-wrap");
            var title = tab.querySelector(".wf-workflow-tab-title");
            if (!wrap || !title) return;
            title.classList.remove("wf-workflow-tab-title--marquee");
            wrap.classList.remove("wf-workflow-tab-title-wrap--marquee");
            title.style.removeProperty("--marquee-distance");
            var textWidth = title.scrollWidth;
            var available = wrap.clientWidth;
            if (textWidth <= available + 1) return;
            title.classList.add("wf-workflow-tab-title--marquee");
            wrap.classList.add("wf-workflow-tab-title-wrap--marquee");
            title.style.setProperty("--marquee-distance", (textWidth - available) + "px");
        });
    }

    function initLoopTicketTitleMarquees(rootEl) {
        (rootEl || document).querySelectorAll(".wf-loop-ticket-title-wrap").forEach(function (wrap) {
            if (wrap.dataset.marqueeInit === "done") return;
            var track = wrap.querySelector(".wf-loop-ticket-title-track");
            if (!track) {
                wrap.dataset.marqueeInit = "done";
                return;
            }
            var first = track.querySelector("span");
            if (!first) {
                wrap.dataset.marqueeInit = "done";
                return;
            }
            var text = (first.textContent || "").trim();
            if (!text) {
                wrap.dataset.marqueeInit = "done";
                return;
            }
            requestAnimationFrame(function () {
                if (wrap.dataset.marqueeInit === "done") return;
                if (track.scrollWidth <= wrap.clientWidth + 1) {
                    wrap.dataset.marqueeInit = "done";
                    return;
                }
                wrap.dataset.marqueeInit = "done";
                wrap.classList.add("wf-loop-ticket-title-wrap--marquee");
                var clone = first.cloneNode(true);
                clone.setAttribute("aria-hidden", "true");
                track.appendChild(clone);
                var duration = Math.max(10, Math.round(track.scrollWidth / 40));
                track.style.setProperty("--kb-marquee-duration", duration + "s");
            });
        });
    }

    var _workflowTabMarqueeResizeTimer = null;
    window.addEventListener("resize", function () {
        clearTimeout(_workflowTabMarqueeResizeTimer);
        _workflowTabMarqueeResizeTimer = setTimeout(function () {
            scheduleWorkflowTabMarquees();
            initLoopTicketTitleMarquees();
        }, 150);
    });

    function findWorkflowTicketKeyById(ticketId) {
        var keys = Object.keys(workflowBoardTicketByKey || {});
        for (var i = 0; i < keys.length; i++) {
            var item = workflowBoardTicketByKey[keys[i]];
            if (item && item.ticket && String(item.ticket.id) === String(ticketId)) return keys[i];
        }
        return "";
    }

    var _workflowTicketDiscussInFlight = false;

    function persistWorkflowSourceChatId(chatId) {
        if (chatId == null || chatId < 1) return;
        try {
            sessionStorage.setItem("decisions_source_chat_id", String(Number(chatId)));
        } catch (e) { /* ignore */ }
    }

    function pickWorkflowChatIdFromList(data) {
        if (!data || !Array.isArray(data.chats)) return null;
        var present = {};
        var i, c, nid;
        for (i = 0; i < data.chats.length; i++) {
            c = data.chats[i];
            if (c && c.id != null) {
                nid = typeof c.id === "number" ? c.id : parseInt(c.id, 10);
                if (!isNaN(nid) && nid >= 1) present[nid] = true;
            }
        }
        function coercePick(v) {
            if (v == null) return null;
            var n = typeof v === "number" ? v : parseInt(v, 10);
            if (isNaN(n) || n < 1) return null;
            return present[n] ? n : null;
        }
        var agent = coercePick(data.agent_current_chat_id);
        if (agent != null) return agent;
        var last = coercePick(data.last_chat_id);
        if (last != null) return last;
        if (data.chats.length && data.chats[0].id != null) {
            nid = typeof data.chats[0].id === "number" ? data.chats[0].id : parseInt(data.chats[0].id, 10);
            if (!isNaN(nid) && nid >= 1) return nid;
        }
        return null;
    }

    function resolveWorkflowChatIdForTicketDiscuss() {
        try {
            var stored = sessionStorage.getItem("decisions_source_chat_id");
            if (stored) {
                var parsed = parseInt(stored, 10);
                if (!isNaN(parsed) && parsed >= 1) return Promise.resolve(parsed);
            }
        } catch (e) { /* ignore */ }
        if (window.DecisionsWebChat && typeof window.DecisionsWebChat.getSourceChatIdForTickets === "function") {
            var direct = window.DecisionsWebChat.getSourceChatIdForTickets();
            if (direct != null && direct >= 1) {
                persistWorkflowSourceChatId(direct);
                return Promise.resolve(direct);
            }
        }
        return workflowApiFetch("/api/agent-conversations").then(function (data) {
            var cid = pickWorkflowChatIdFromList(data);
            if (cid != null) return cid;
            return workflowApiFetch("/api/agent-conversations", {
                method: "POST",
                body: {},
            }).then(function (created) {
                if (!created || created.id == null) throw new Error("Could not create a chat");
                var nc = typeof created.id === "number" ? created.id : parseInt(created.id, 10);
                if (isNaN(nc) || nc < 1) throw new Error("Invalid chat id from create");
                return nc;
            });
        }).then(function (chatId) {
            persistWorkflowSourceChatId(chatId);
            return chatId;
        });
    }

    function startWorkflowTicketDiscussion(ticket, isLocal) {
        if (!ticket) {
            snack("No ticket to discuss", "error");
            return;
        }
        if (_workflowTicketDiscussInFlight) return;
        var opt = currentWorkflowBoardOption();
        var boardData = workflowBoardRenderState.data || {};
        var src = opt && opt.source ? opt.source : "database";
        var boardLabel = (boardData && boardData.name) ? boardData.name : (opt && opt.label ? opt.label : "");
        var localBoardId = null;
        if (opt) {
            if (src === "database" && opt.id != null) {
                localBoardId = opt.id;
            } else if (boardData && boardData.local_id) {
                localBoardId = boardData.local_id;
            } else if (opt.local_id) {
                localBoardId = opt.local_id;
            }
        }
        _workflowTicketDiscussInFlight = true;
        snack("Sending ticket to the orchestrator…", "info");
        resolveWorkflowChatIdForTicketDiscuss()
            .then(function (chatId) {
                return workflowApiFetch("/api/tickets/tickets/engage-orchestrator", {
                    method: "POST",
                    body: {
                        chat_id: chatId,
                        ticket: ticket,
                        is_local: !!isLocal,
                        local_board_id: localBoardId,
                        source: src,
                        board_name: boardLabel,
                    },
                });
            })
            .then(function (res) {
                var brief = (res && res.display_message) ? res.display_message : "Ticket sent to the orchestrator";
                snack(brief, "success");
            })
            .catch(function (e) {
                snack("Could not reach the agent: " + (e && e.message ? e.message : String(e)), "error");
            })
            .finally(function () {
                _workflowTicketDiscussInFlight = false;
            });
    }

    function ensureWorkflowTicketUi() {
        if (workflowTicketUi) return workflowTicketUi;
        if (!window.KanbanTicketUi) return null;
        workflowTicketUi = window.KanbanTicketUi.create({
            esc: esc,
            stripHtml: stripHtml,
            truncate: function (s, maxLen) {
                if (!s) return "";
                s = String(s).replace(/\s+/g, " ").trim();
                return s.length > maxLen ? s.substring(0, maxLen) + "…" : s;
            },
            setPriorityButtons: function () {},
            setTicketComplexity: function () {},
            renderModalLinks: function () {},
            switchTicketTab: function () {},
            showSnackbar: snack,
            prepareExternalTicketModal: function () {},
            openTicketModal: function (ticketId) {
                var key = findWorkflowTicketKeyById(ticketId);
                if (key) openWorkflowBoardTicket(key);
            },
            copyAndPushExternalTicket: function () {
                snack("Use Ticket Boards to run actions on external tickets", "info");
            },
            openSendWorkflowModal: function (ticket, source) {
                if (!ticket) return;
                if (currentWorkflowId) {
                    var isLocal = !source || source === "database";
                    if (!isLocal) {
                        snack("Link external tickets from Ticket Boards", "info");
                        return;
                    }
                    api("PATCH", "/tickets/tickets/" + encodeURIComponent(ticket.id), {
                        linked_workflow_id: currentWorkflowId
                    }).then(function () {
                        snack("Ticket linked to workflow", "success");
                        var select = document.getElementById("wf-board-select");
                        if (select && select.value) loadWorkflowBoardTickets(select.value);
                        loadWorkflowTicketQueue();
                    }).catch(function (e) { snack(e.message || "Failed to link ticket", "error"); });
                    return;
                }
                snack("Select a workflow first", "error");
            },
            openCopyModal: function () {
                snack("Use Ticket Boards to copy external tickets", "info");
            },
            apiFetch: workflowApiFetch,
            sendTicketToProjectById: function (ticketId, btnEl) {
                if (btnEl) btnEl.disabled = true;
                workflowApiFetch("/api/tickets/tickets/" + ticketId + "/send-to-project", { method: "POST" })
                    .then(function (r) { snack((r && r.message) || "Sent to project", "success"); })
                    .catch(function (e) { snack(e.message || "Failed to send to project", "error"); })
                    .finally(function () { if (btnEl) btnEl.disabled = false; });
            },
            sendTicketToAgentById: function (ticketId, btnEl) {
                var ticket = null;
                Object.keys(workflowBoardTicketByKey || {}).some(function (key) {
                    var item = workflowBoardTicketByKey[key];
                    if (item && item.ticket && String(item.ticket.id) === String(ticketId)) {
                        ticket = item.ticket;
                        return true;
                    }
                    return false;
                });
                if (!ticket) {
                    snack("Could not find ticket to send to orchestrator", "error");
                    return;
                }
                var opt = currentWorkflowBoardOption();
                var isLocal = !!(opt && opt.source === "database");
                startWorkflowTicketDiscussion(ticket, isLocal);
            },
            pushTicketToCli: function (ticketId, btnEl) {
                if (btnEl) btnEl.disabled = true;
                openTicketInWorkflowCli(ticketId)
                    .then(function () { snack("Ticket opened in CLI", "success"); })
                    .catch(function (e) { snack(e.message || "Failed to open ticket in CLI", "error"); })
                    .finally(function () { if (btnEl) btnEl.disabled = false; });
            },
            reloadCurrentDatabaseBoard: function () {
                var select = document.getElementById("wf-board-select");
                if (select && select.value) loadWorkflowBoardTickets(select.value);
            },
            showKanbanConfirm: function (opts) {
                opts = opts || {};
                if (window.DecisionsAPI && typeof window.DecisionsAPI.confirm === "function") {
                    window.DecisionsAPI.confirm(opts).then(function (confirmed) {
                        if (confirmed && typeof opts.onConfirm === "function") opts.onConfirm();
                        if (!confirmed && typeof opts.onCancel === "function") opts.onCancel();
                    });
                }
            },
            hideKanbanConfirm: function () {},
            startTicketDiscussion: function (ticket, isLocal) {
                startWorkflowTicketDiscussion(ticket, isLocal);
            },
            getCurrentBoard: function () {
                var opt = currentWorkflowBoardOption();
                if (!opt) return null;
                return { id: opt.id, source: opt.source, extUrl: opt.url || "" };
            },
            getCurrentBoardData: function () {
                return workflowBoardRenderState.data || {};
            },
            addTicketToWorkflowQueue: function (ticket, isLocal, btnEl) {
                if (!ticket) return;
                var ticketKey = findWorkflowTicketKeyById(ticket.id);
                if (!ticketKey) {
                    var matchId = ticket.id || ticket.key || ticket.external_id || "";
                    Object.keys(workflowBoardTicketByKey || {}).forEach(function (key) {
                        if (ticketKey) return;
                        var item = workflowBoardTicketByKey[key];
                        if (!item || !item.ticket) return;
                        var itemId = item.ticket.id || item.ticket.key || item.ticket.external_id || "";
                        if (matchId && itemId && String(matchId) === String(itemId)) ticketKey = key;
                    });
                }
                addWorkflowBoardTicketToQueue(ticketKey, btnEl);
            },
            showRunPopover: function () {}
        });
        return workflowTicketUi;
    }

    function workflowTicketKey(selected, lane, ticket) {
        var boardKey = selected ? selected.value : "board";
        var laneKey = lane && lane.id != null ? lane.id : (lane && lane.name ? lane.name : "lane");
        var ticketKey = ticket && ticket.id != null ? ticket.id : (ticket && ticket.title ? ticket.title : "ticket");
        return boardKey + "::" + String(laneKey) + "::" + String(ticketKey);
    }

    function workflowPayloadLinkKey(payload) {
        if (!payload) return "";
        var source = (payload.source || payload.external_source || "database").toLowerCase();
        if (source !== "database") {
            var externalId = payload.external_id || payload.ticket_id || "";
            return externalId ? (source + ":" + String(externalId)) : "";
        }
        return payload.ticket_id ? ("database:" + String(payload.ticket_id)) : "";
    }

    function workflowTicketExternalLinkKey(selected, ticket) {
        if (!selected || !ticket || selected.source === "database") return "";
        var externalId = ticket.id || ticket.key || ticket.external_id || "";
        if (!externalId) return "";
        return String(selected.source).toLowerCase() + ":" + String(externalId);
    }

    function workflowStatusBadge(ticket) {
        var raw = String((ticket && (ticket.workflow_status || ticket.status)) || "").toLowerCase();
        if (raw === "running" || raw === "waiting" || raw === "in_progress" || raw === "in progress") {
            return '<span class="shrink-0 rounded border border-blue-400/40 bg-blue-500/10 px-1.5 py-0.5 text-[10px] text-blue-200">In progress</span>';
        }
        if (raw === "done" || raw === "completed" || raw === "complete") {
            return '<span class="shrink-0 rounded border border-green-400/40 bg-green-500/10 px-1.5 py-0.5 text-[10px] text-green-200">Done</span>';
        }
        return "";
    }

    function workflowListDragHandleHtml(draggable, title) {
        title = title || "Drag";
        var gripSvg =
            '<svg width="10" height="16" viewBox="0 0 10 16" fill="currentColor" aria-hidden="true">' +
            '<circle cx="2.5" cy="2" r="1.2"/><circle cx="7.5" cy="2" r="1.2"/>' +
            '<circle cx="2.5" cy="8" r="1.2"/><circle cx="7.5" cy="8" r="1.2"/>' +
            '<circle cx="2.5" cy="14" r="1.2"/><circle cx="7.5" cy="14" r="1.2"/>' +
            "</svg>";
        if (!draggable) {
            return '<span class="kb-ticket-list-drag-handle kb-ticket-list-drag-handle--static" aria-hidden="true">' + gripSvg + "</span>";
        }
        return '<span class="kb-ticket-list-drag-handle" title="' + esc(title) + '" aria-label="' + esc(title) + '">' + gripSvg + "</span>";
    }

    function workflowBoardGripMouseMove(evt) {
        if (!workflowBoardDragState) return;
        rememberWorkflowDragPoint(evt);
        positionWorkflowBoardDragGhost(evt);
        var overDropZone = workflowDropZoneContainsPoint(evt);
        workflowDropZoneHoverDepth = overDropZone ? 1 : 0;
        setWorkflowTicketDropTargetActive(overDropZone);
    }

    function workflowBoardGripMouseUp(evt) {
        if (!workflowBoardDragState) return;
        rememberWorkflowDragPoint(evt);
        var payload = workflowBoardDragState.payload;
        var shouldDrop = payload && workflowDropZoneContainsPoint(evt);
        finishWorkflowBoardMouseDrag();
        if (shouldDrop) handleWorkflowTicketDropPayload(payload);
    }

    function stopWorkflowBoardGripMouseTracking() {
        window.removeEventListener("mousemove", workflowBoardGripMouseMove, true);
        window.removeEventListener("mouseup", workflowBoardGripMouseEnd, true);
    }

    function workflowBoardGripMouseEnd(evt) {
        stopWorkflowBoardGripMouseTracking();
        workflowBoardGripMouseUp(evt);
    }

    function startWorkflowBoardGripMouseTracking() {
        stopWorkflowBoardGripMouseTracking();
        window.addEventListener("mousemove", workflowBoardGripMouseMove, true);
        window.addEventListener("mouseup", workflowBoardGripMouseEnd, true);
    }

    function bindWorkflowBoardGripMouseDrag(handle, row) {
        if (!handle || !row || handle.dataset.wfGripMouseBound === "1") return;
        handle.dataset.wfGripMouseBound = "1";
        handle.addEventListener("mousedown", function (evt) {
            if (evt.button !== 0 || workflowBoardDragState) return;
            if (row.dataset.draggable !== "true" || handle.disabled) return;
            var ticketKey = row.dataset.ticketKey || "";
            if (!ticketKey) return;
            evt.preventDefault();
            evt.stopPropagation();
            if (!beginWorkflowBoardMouseDrag(row, ticketKey, evt)) return;
            startWorkflowBoardGripMouseTracking();
        });
    }

    function upgradeWorkflowBoardTicketGrip(row, canDrag) {
        if (!row) return null;
        var handle = row.querySelector(".kb-ticket-list-drag-handle");
        if (!handle) return null;
        if (canDrag && handle.tagName !== "BUTTON") {
            var btn = document.createElement("button");
            btn.type = "button";
            btn.className = "kb-ticket-list-drag-handle wf-board-ticket-grip";
            btn.title = "Drag to workflow queue";
            btn.setAttribute("aria-label", "Drag to workflow queue");
            btn.innerHTML = handle.innerHTML;
            handle.parentNode.replaceChild(btn, handle);
            handle = btn;
        } else if (!canDrag && handle.tagName === "BUTTON") {
            var span = document.createElement("span");
            span.className = "kb-ticket-list-drag-handle kb-ticket-list-drag-handle--static";
            span.setAttribute("aria-hidden", "true");
            span.innerHTML = handle.innerHTML;
            handle.parentNode.replaceChild(span, handle);
            handle = span;
        }
        if (handle.tagName === "BUTTON") {
            handle.disabled = !canDrag;
            handle.classList.toggle("wf-board-ticket-grip", canDrag);
            handle.title = canDrag ? "Drag to workflow queue" : "";
            if (canDrag) bindWorkflowBoardGripMouseDrag(handle, row);
        }
        return handle;
    }

    function normalizeWorkflowPriority(value) {
        var pri = String(value || "medium").toLowerCase();
        if (pri !== "critical" && pri !== "high" && pri !== "low") pri = "medium";
        return pri;
    }

    function workflowComplexityNumeral(level) {
        level = normalizeComplexity(level);
        return level === "low" ? "I" : (level === "high" ? "III" : "II");
    }

    function workflowPriorityBadgeHtml(priority, opts) {
        opts = opts || {};
        var pri = normalizeWorkflowPriority(priority);
        var title = opts.title || (opts.interactive && !opts.locked ? "Change priority" : ("Priority: " + pri));
        var classes = "kb-metric-badge kb-pri-" + pri;
        if (opts.interactive) classes += " wf-queue-metric-badge";
        if (opts.interactive && !opts.locked) {
            return '<button type="button" class="' + classes + '" title="' + esc(title) + '" aria-label="' + esc(title) + '" aria-haspopup="menu" data-metric="priority" data-ticket-id="' + esc(opts.ticketId || "") + '">' + esc(pri) + "</button>";
        }
        return '<span class="' + classes + '" title="' + esc(title) + '">' + esc(pri) + "</span>";
    }

    function workflowComplexityBadgeHtml(complexity, opts) {
        opts = opts || {};
        var level = normalizeComplexity(complexity);
        var numeral = workflowComplexityNumeral(level);
        var title = opts.title || (opts.interactive && !opts.locked ? "Change complexity" : ("Complexity: " + level));
        var classes = "kb-metric-badge kb-complexity-numeral kb-cx-" + level;
        if (opts.interactive) classes += " wf-queue-metric-badge";
        if (opts.interactive && !opts.locked) {
            return '<button type="button" class="' + classes + '" title="' + esc(title) + '" aria-label="' + esc(title) + '" aria-haspopup="menu" data-metric="complexity" data-ticket-id="' + esc(opts.ticketId || "") + '">' + numeral + "</button>";
        }
        return '<span class="' + classes + '" title="' + esc(title) + '">' + numeral + "</span>";
    }

    function workflowQueueTicketFromApi(ticket) {
        ticket = ticket || {};
        return {
            id: ticket.id,
            title: ticket.title || "",
            description: ticket.description || "",
            priority: ticket.priority || "medium",
            complexity: ticket.complexity || "medium",
            position: ticket.position,
            workflow_queue_position: ticket.workflow_queue_position || 0,
            workflow_status: ticket.workflow_status || "",
            linked_workflow_id: ticket.linked_workflow_id,
            linked_project_id: ticket.linked_project_id || ticket.board_default_project_id || null,
            linked_project_name: ticket.linked_project_name || ticket.board_default_project_name || null,
            linked_project_folder: ticket.linked_project_folder || ticket.board_default_project_folder || null,
            board_default_project_id: ticket.board_default_project_id || null,
            board_default_project_name: ticket.board_default_project_name || null,
            board_default_project_folder: ticket.board_default_project_folder || null,
            board_id: ticket.board_id,
            board_name: ticket.board_name || "",
            external_source: ticket.external_source || "",
            external_id: ticket.external_id || "",
            source_provider: ticket.source_provider || "",
            source_external_id: ticket.source_external_id || "",
            cli_route: ticket.cli_route || null,
            time_spent: ticket.time_spent || "",
            time_estimate: ticket.time_estimate || ""
        };
    }

    function fetchWorkflowQueueTicketRecord(ticketId) {
        return api("GET", "/tickets/tickets/" + encodeURIComponent(ticketId))
            .then(function (ticket) { return workflowQueueTicketFromApi(ticket); });
    }

    function appendWorkflowQueueTicket(ticket) {
        if (!ticket || !ticket.id) return;
        var exists = workflowQueueTickets.some(function (item) { return String(item.id) === String(ticket.id); });
        if (!exists) workflowQueueTickets.push(ticket);
        workflowQueueTickets.sort(function (a, b) {
            return (a.workflow_queue_position || 0) - (b.workflow_queue_position || 0) || (a.id || 0) - (b.id || 0);
        });
        renderWorkflowTickets(workflowQueueTickets);
        refreshWorkflowBoardTicketsFromQueue();
    }

    function workflowBoardTicketRowForKey(ticketKey) {
        var escapedKey = window.CSS && CSS.escape ? CSS.escape(ticketKey) : String(ticketKey).replace(/"/g, '\\"');
        return document.querySelector('.wf-board-ticket-row[data-ticket-key="' + escapedKey + '"]');
    }

    function isLocalDatabaseTicketId(value) {
        return /^\d+$/.test(String(value == null ? "" : value));
    }

    function isExternalWorkflowBoardPayload(payload) {
        if (!payload || payload.type !== "workflow-board-ticket") return false;
        if (payload.external_source) return true;
        var source = String(payload.source || "");
        if (source && source !== "database") return true;
        if (payload.external_id) return true;
        return !isLocalDatabaseTicketId(payload.ticket_id);
    }

    function workflowBoardTicketDragEmptyImage() {
        if (!workflowBoardTicketDragEmptyImage._img) {
            var img = new Image();
            img.src = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";
            workflowBoardTicketDragEmptyImage._img = img;
        }
        return workflowBoardTicketDragEmptyImage._img;
    }

    function positionWorkflowBoardDragGhost(evt) {
        if (!workflowBoardDragGhostEl || !evt) return;
        workflowBoardDragGhostEl.style.left = (evt.clientX + 12) + "px";
        workflowBoardDragGhostEl.style.top = (evt.clientY + 10) + "px";
    }

    function removeWorkflowBoardDragGhost() {
        if (workflowBoardDragGhostEl && workflowBoardDragGhostEl.parentNode) {
            workflowBoardDragGhostEl.parentNode.removeChild(workflowBoardDragGhostEl);
        }
        workflowBoardDragGhostEl = null;
    }

    function replaceWorkflowDragHandle(row) {
        if (!row) return null;
        var grip = row.querySelector(".kb-ticket-list-drag-handle");
        if (!grip || grip.dataset.wfGripReplaced === "1") return grip;
        var fresh = grip.cloneNode(true);
        grip.parentNode.replaceChild(fresh, grip);
        fresh.dataset.wfGripReplaced = "1";
        return fresh;
    }

    function workflowTicketDragBlockedTarget(evt) {
        if (!evt || !evt.target || !evt.target.closest) return false;
        return !!(
            evt.target.closest(".kb-ticket-list-actions")
            || evt.target.closest(".wf-workflow-queue-actions")
            || evt.target.closest(".wf-queue-metric-badge")
            || evt.target.closest("button:not(.kb-ticket-list-drag-handle)")
            || evt.target.closest("a")
        );
    }

    function workflowBoardDragImageOffset(row, evt) {
        var rect = row.getBoundingClientRect();
        var clientX = evt && typeof evt.clientX === "number" ? evt.clientX : rect.left + 16;
        var clientY = evt && typeof evt.clientY === "number" ? evt.clientY : rect.top + 16;
        return {
            x: Math.max(0, Math.min(rect.width, clientX - rect.left)),
            y: Math.max(0, Math.min(rect.height, clientY - rect.top)),
        };
    }

    function createWorkflowBoardDragGhost(row, evt) {
        if (!row) return;
        removeWorkflowBoardDragGhost();
        var rect = row.getBoundingClientRect();
        var ghost = row.cloneNode(true);
        ghost.setAttribute("aria-hidden", "true");
        ghost.classList.remove("dragging");
        ghost.style.margin = "0";
        ghost.style.width = rect.width + "px";
        ghost.style.maxWidth = rect.width + "px";
        var shell = document.createElement("div");
        shell.className = "wf-ticket-list-surface wf-board-ticket-drag-ghost-shell";
        shell.style.width = rect.width + "px";
        shell.appendChild(ghost);
        document.body.appendChild(shell);
        workflowBoardDragGhostEl = shell;
        positionWorkflowBoardDragGhost(evt);
    }

    function bindWorkflowTicketRowDragSources(row, handlers, options) {
        options = options || {};
        var gripOnly = !!options.gripOnly;
        if (!row || row.dataset.wfTicketDragBound === "1") return;
        row.dataset.wfTicketDragBound = "1";
        var grip = replaceWorkflowDragHandle(row);
        function onDragStart(evt) {
            if (workflowTicketDragBlockedTarget(evt)) {
                evt.preventDefault();
                return;
            }
            if (handlers.onDragStart) handlers.onDragStart(evt, row);
        }
        function onDrag(evt) {
            rememberWorkflowDragPoint(evt);
            positionWorkflowBoardDragGhost(evt);
            if (handlers.onDrag) handlers.onDrag(evt, row);
        }
        function onDragEnd(evt) {
            row.classList.remove("dragging");
            removeWorkflowBoardDragGhost();
            if (handlers.onDragEnd) handlers.onDragEnd(evt, row);
        }
        row.draggable = false;
        if (!gripOnly) {
            row.draggable = true;
            row.addEventListener("dragstart", onDragStart);
            row.addEventListener("drag", onDrag);
            row.addEventListener("dragend", onDragEnd);
        }
        if (grip) {
            grip.draggable = !!options.draggable;
            if (!options.draggable) return;
            grip.addEventListener("dragstart", function (evt) {
                evt.stopPropagation();
                onDragStart(evt);
            });
            grip.addEventListener("drag", onDrag);
            grip.addEventListener("dragend", onDragEnd);
        }
    }

    function workflowExternalLinkKeyFromTicketRecord(ticket) {
        if (!ticket) return "";
        var source = ticket.external_source || ticket.source_provider || "";
        var externalId = ticket.external_id || ticket.source_external_id || "";
        if (!source || !externalId) return "";
        return String(source).toLowerCase() + ":" + String(externalId);
    }

    function isBoardTicketQueuedInCurrentWorkflow(item) {
        var ticket = item && item.ticket;
        if (!ticket) return false;
        var queuedById = (workflowQueueTickets || []).some(function (queued) {
            return ticket.id != null && queued.id != null && String(queued.id) === String(ticket.id);
        });
        if (queuedById) return true;
        if (item.selected && item.selected.source === "database" && ticket.id != null) {
            var localKey = "database:" + String(ticket.id);
            if (workflowLinkedLocalTicketKeys[localKey]) return true;
        }
        var externalLinkKey = workflowTicketExternalLinkKey(item.selected, ticket);
        return !!(externalLinkKey && workflowLinkedExternalTicketKeys[externalLinkKey]);
    }

    function workflowBoardTicketLinkState(item) {
        var ticket = item.ticket;
        var selected = item.selected;
        var externalLinkKey = workflowTicketExternalLinkKey(selected, ticket);
        var localLinkKey = ticket.id ? ("database:" + String(ticket.id)) : "";
        var isExternallyLinked = !!(externalLinkKey && workflowLinkedExternalTicketKeys[externalLinkKey]);
        var isPendingLink = !!((externalLinkKey && workflowPendingTicketLinks[externalLinkKey]) || (localLinkKey && workflowPendingTicketLinks[localLinkKey]));
        var isQueuedInCurrentWorkflow = isBoardTicketQueuedInCurrentWorkflow(item);
        var linkedWorkflowId = ticket.linked_workflow_id;
        var linkedToCurrentWorkflow = !!(
            currentWorkflowId
            && linkedWorkflowId != null
            && String(linkedWorkflowId) === String(currentWorkflowId)
        );
        var isLinkedToWorkflow = linkedToCurrentWorkflow || isExternallyLinked || isQueuedInCurrentWorkflow;
        var boardHasProject = !!(selected && selected.default_project_id);
        var hasTicketIdentity = !!(ticket.id || ticket.key || ticket.external_id);
        return {
            isLinkedToWorkflow: isLinkedToWorkflow,
            isPendingLink: isPendingLink,
            blockedByMissingProject: !isLinkedToWorkflow && !isPendingLink && !boardHasProject,
            canDragToWorkflow: !!(hasTicketIdentity && !isLinkedToWorkflow && !isPendingLink && boardHasProject),
        };
    }

    function refreshWorkflowBoardTicketsFromQueue() {
        rebuildWorkflowQueueExternalLinkIndex();
        Object.keys(workflowBoardTicketByKey || {}).forEach(function (ticketKey) {
            var item = workflowBoardTicketByKey[ticketKey];
            if (!item || !item.ticket) return;
            if (!isBoardTicketQueuedInCurrentWorkflow(item)) {
                var linkedWorkflowId = item.ticket.linked_workflow_id;
                if (
                    currentWorkflowId
                    && linkedWorkflowId != null
                    && String(linkedWorkflowId) === String(currentWorkflowId)
                ) {
                    item.ticket.linked_workflow_id = null;
                }
            }
            syncWorkflowBoardTicketRowUi(ticketKey);
        });
        refreshWorkflowLaneAddAllButtons();
    }

    function rebuildWorkflowQueueExternalLinkIndex() {
        workflowLinkedExternalTicketKeys = {};
        workflowLinkedLocalTicketKeys = {};
        (workflowQueueTickets || []).forEach(function (ticket) {
            var source = ticket.external_source || ticket.source_provider || "";
            var externalId = ticket.external_id || ticket.source_external_id || "";
            if (source && externalId) {
                var normalizedSource = String(source).toLowerCase();
                var linkKey = normalizedSource + ":" + String(externalId);
                if (normalizedSource === "database") workflowLinkedLocalTicketKeys[linkKey] = true;
                else workflowLinkedExternalTicketKeys[linkKey] = true;
            }
        });
    }

    function finishWorkflowBoardMouseDrag() {
        var state = workflowBoardDragState;
        stopWorkflowBoardGripMouseTracking();
        workflowBoardDragState = null;
        workflowBoardDragPayload = null;
        workflowLastDragPoint = null;
        document.body.classList.remove("wf-board-pointer-dragging");
        if (state && state.row) state.row.classList.remove("dragging");
        removeWorkflowBoardDragGhost();
        setWorkflowTicketDropTargetActive(false);
        workflowDropZoneHoverDepth = 0;
    }

    function beginWorkflowBoardMouseDrag(row, ticketKey, evt) {
        var item = workflowBoardTicketByKey[ticketKey];
        if (!item || !item.ticket) return false;
        var state = workflowBoardTicketLinkState(item);
        if (!state.canDragToWorkflow) return false;
        if (!item.selected || !item.selected.default_project_id) {
            snack("Link this board to a project before adding tickets to a workflow", "error");
            return false;
        }
        var payload = workflowBoardTicketDropPayload(ticketKey);
        if (!payload) return false;
        if (!hasWorkflowQueueTarget()) {
            snack("Select a workflow before adding tickets to its queue", "error");
            return false;
        }
        switchTab("tickets", { persist: false });
        workflowBoardDragState = { row: row, ticketKey: ticketKey, payload: payload };
        workflowBoardDragPayload = payload;
        workflowLastDragPoint = null;
        row.classList.add("dragging");
        createWorkflowBoardDragGhost(row, evt);
        document.body.classList.add("wf-board-pointer-dragging");
        workflowDropZoneHoverDepth = workflowDropZoneContainsPoint(evt) ? 1 : 0;
        setWorkflowTicketDropTargetActive(workflowDropZoneHoverDepth > 0);
        return true;
    }

    function initWorkflowBoardTicketMouseDrag() {
        if (workflowBoardMouseDragBound) return;
        workflowBoardMouseDragBound = true;
        document.addEventListener("selectstart", function (evt) {
            if (workflowBoardDragState) evt.preventDefault();
        });
    }

    function attachWorkflowQueueTicketDrag(row) {
        if (!row || row.dataset.wfQueueDragBound === "1") return;
        row.dataset.wfQueueDragBound = "1";
        bindWorkflowTicketRowDragSources(row, {
            onDragStart: function (evt) {
                workflowQueueDragTicketId = row.dataset.ticketId || "";
                if (!workflowQueueDragTicketId) {
                    evt.preventDefault();
                    return;
                }
                workflowLastDragPoint = null;
                row.classList.add("dragging");
                createWorkflowBoardDragGhost(row, evt);
                evt.dataTransfer.effectAllowed = "move";
                evt.dataTransfer.setData("text/plain", workflowQueueDragTicketId);
            },
            onDragEnd: function () {
                workflowQueueDragTicketId = null;
            }
        }, { gripOnly: true, draggable: true });
    }

    function syncWorkflowBoardTicketRowUi(ticketKey, rowEl) {
        var item = workflowBoardTicketByKey[ticketKey];
        var row = rowEl || workflowBoardTicketRowForKey(ticketKey);
        if (!item || !item.ticket || !row) return;
        var state = workflowBoardTicketLinkState(item);
        row.dataset.linkedWorkflow = state.isLinkedToWorkflow ? "true" : "false";
        row.classList.toggle("wf-board-ticket-linked", state.isLinkedToWorkflow);
        row.classList.toggle("wf-board-ticket-pending", state.isPendingLink);
        row.classList.toggle("opacity-55", state.blockedByMissingProject);
        var handle = row.querySelector(".kb-ticket-list-drag-handle");
        row.draggable = false;
        row.dataset.draggable = state.canDragToWorkflow ? "true" : "false";
        upgradeWorkflowBoardTicketGrip(row, state.canDragToWorkflow);
        var addBtn = row.querySelector(".kb-act-add-workflow");
        if (addBtn) {
            var canAdd = !!(hasWorkflowQueueTarget() && state.canDragToWorkflow);
            var addWrap = addBtn.closest(".kb-card-action-tip");
            var showAdd = !!(hasWorkflowQueueTarget() && !state.isLinkedToWorkflow && !state.isPendingLink);
            if (addWrap) {
                addWrap.hidden = !showAdd;
                addWrap.style.display = showAdd ? "" : "none";
            } else {
                addBtn.hidden = !showAdd;
                addBtn.style.display = showAdd ? "" : "none";
            }
            addBtn.disabled = !canAdd;
            addBtn.title = canAdd
                ? "Add to workflow queue"
                : (state.isPendingLink
                    ? "Adding to workflow queue…"
                    : (state.isLinkedToWorkflow ? "Already in workflow queue" : "Cannot add to workflow"));
            addBtn.setAttribute("aria-label", addBtn.title);
        }
    }

    function refreshWorkflowLaneAddAllButtons() {
        var list = document.getElementById("wf-board-ticket-list");
        if (!list) return;
        list.querySelectorAll(".wf-lane-add-all-board-tickets").forEach(function (btn) {
            var laneId = btn.dataset.laneId || "";
            btn.disabled = !hasWorkflowQueueTarget() || getAddableBoardTicketItems(laneId).length === 0;
        });
    }

    function rememberWorkflowBoardTicketSource(localTicketId, payload) {
        if (!localTicketId || !payload || !payload.ticket_key) return;
        workflowLocalTicketSourceKeys[String(localTicketId)] = String(payload.ticket_key);
    }

    function applyWorkflowBoardTicketLinkedState(ticketKey, payload) {
        if (!ticketKey) return;
        var item = workflowBoardTicketByKey[ticketKey];
        if (item && item.ticket && currentWorkflowId) {
            item.ticket.linked_workflow_id = parseInt(currentWorkflowId, 10);
        }
        if (payload) {
            var externalKey = workflowPayloadLinkKey(payload);
            if (externalKey) workflowLinkedExternalTicketKeys[externalKey] = true;
        }
        syncWorkflowBoardTicketRowUi(ticketKey);
        refreshWorkflowLaneAddAllButtons();
    }

    function restoreWorkflowBoardTicketAfterQueueRemove(ticketId, externalKey) {
        if (ticketId) {
            delete workflowPendingTicketLinks["database:" + String(ticketId)];
            delete workflowLocalTicketSourceKeys[String(ticketId)];
        }
        if (externalKey) {
            var normalizedExternalKey = String(externalKey).toLowerCase();
            delete workflowLinkedExternalTicketKeys[normalizedExternalKey];
            Object.keys(workflowLinkedExternalTicketKeys).forEach(function (key) {
                if (String(key).toLowerCase() === normalizedExternalKey) {
                    delete workflowLinkedExternalTicketKeys[key];
                }
            });
        }
        refreshWorkflowBoardTicketsFromQueue();
    }

    function workflowBoardTicketDropPayload(ticketKey) {
        var item = workflowBoardTicketByKey[ticketKey];
        if (!item || !item.ticket || !item.selected) return null;
        var ticket = item.ticket;
        var selected = item.selected;
        var isExternal = selected.source !== "database";
        var destinationBoard = isExternal ? workflowDatabaseBoardForProject(selected.default_project_id) : null;
        return {
            type: "workflow-board-ticket",
            ticket_key: ticketKey,
            ticket_id: ticket.id,
            title: ticket.title || ticket.name || "Untitled ticket",
            description: ticketTextValue(ticket.description || ticket.desc || ""),
            priority: ticket.priority || "medium",
            complexity: ticket.complexity || "",
            source: selected.source,
            external_source: isExternal ? selected.source : "",
            external_id: isExternal ? String(ticket.id || ticket.key || ticket.external_id || "") : "",
            external_url: ticket.url || ticket.external_url || "",
            media: Array.isArray(ticket.media) ? ticket.media : [],
            todos: Array.isArray(ticket.todos) ? ticket.todos : [],
            board_id: selected.source === "database" ? selected.id : selected.local_id,
            local_board_id: selected.local_id,
            destination_board_id: destinationBoard ? destinationBoard.id : null,
            default_project_id: selected.default_project_id || null
        };
    }

    function getAddableBoardTicketItems(laneId) {
        var items = [];
        Object.keys(workflowBoardTicketByKey || {}).forEach(function (ticketKey) {
            var item = workflowBoardTicketByKey[ticketKey];
            if (!item || !item.ticket || !item.selected) return;
            if (laneId != null && laneId !== "" && item.lane && String(item.lane.id) !== String(laneId)) return;
            if (!workflowBoardTicketLinkState(item).canDragToWorkflow) return;
            var payload = workflowBoardTicketDropPayload(ticketKey);
            if (!payload) return;
            items.push({
                ticketKey: ticketKey,
                ticket: item.ticket,
                selected: item.selected,
                payload: payload,
                lane: item.lane
            });
        });
        return items;
    }

    function bindWorkflowBoardListRow(row, ticket, lane, selected, board) {
        var ticketKey = workflowTicketKey(selected, lane, ticket);
        workflowBoardTicketByKey[ticketKey] = { ticket: ticket, lane: lane, selected: selected, board: board };
        row.classList.add("wf-board-ticket-row");
        row.dataset.ticketKey = ticketKey;
        syncWorkflowBoardTicketRowUi(ticketKey, row);
    }

    function refreshWorkflowBoardTicketDragBindings(rootEl) {
        var root = rootEl || document.getElementById("wf-board-ticket-list");
        if (!root) return;
        root.querySelectorAll(".wf-board-ticket-row").forEach(function (row) {
            var ticketKey = row.dataset.ticketKey || "";
            if (ticketKey) syncWorkflowBoardTicketRowUi(ticketKey, row);
        });
    }

    function ticketTextValue(value) {
        if (value == null) return "";
        if (typeof value === "string") return value;
        if (Array.isArray(value)) return value.map(ticketTextValue).filter(Boolean).join("\n");
        if (typeof value === "object") {
            if (value.text) return ticketTextValue(value.text);
            if (value.content) return ticketTextValue(value.content);
            try { return JSON.stringify(value, null, 2); } catch (e) { return String(value); }
        }
        return String(value);
    }

    function ticketMetaRows(ticket, context) {
        var rows = [];
        if (context && context.selected) rows.push(["Board", context.selected.name + " (" + boardSourceLabel(context.selected.source) + ")"]);
        if (context && context.lane) rows.push(["Column", context.lane.name || ""]);
        if (ticket.id != null) rows.push(["ID", ticket.id]);
        if (ticket.priority) rows.push(["Priority", ticket.priority]);
        if (ticket.complexity) rows.push(["Complexity", ticket.complexity]);
        if (ticket.time_estimate) rows.push(["Estimate", ticket.time_estimate]);
        if (ticket.time_spent) rows.push(["Duration", ticket.time_spent]);
        if (ticket.workflow_status) rows.push(["Workflow", ticket.workflow_status]);
        if (ticket.external_source || ticket.source_provider) rows.push(["Source", ticket.external_source || ticket.source_provider]);
        if (ticket.external_url || ticket.source_url || ticket.url) rows.push(["URL", ticket.external_url || ticket.source_url || ticket.url]);
        return rows.filter(function (row) { return row[1] != null && String(row[1]).trim() !== ""; });
    }

    function ticketMetaField(label, value, isRaw) {
        return '<div class="kb-ticket-meta-field"><div class="kb-ticket-meta-label">' + esc(label) + '</div>' +
            '<div class="kb-ticket-meta-value">' + (isRaw ? (value || "") : esc(String(value || ""))) + "</div></div>";
    }

    function ticketLinkLooksPreviewable(url) {
        var u = String(url || "").toLowerCase();
        return !!u && (
            u.indexOf("/proxy-image?") >= 0 ||
            /\.(png|jpe?g|gif|webp|bmp|svg)(\?|#|$)/.test(u)
        );
    }

    function ticketModalLinkRow(link, isLocal) {
        var url = link.url || "";
        var label = esc(link.title || url || "Link");
        var preview = ticketLinkLooksPreviewable(url)
            ? '<a class="flex-shrink-0" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer"><img src="' + esc(url) + '" alt="' + label + '" class="h-12 w-16 rounded object-cover border border-white/10 bg-black/20" loading="lazy" onerror="this.remove()"></a>'
            : "";
        return '<div class="flex items-center gap-2 text-xs rounded border border-white/10 bg-[#152054]/70 px-2 py-1.5">' +
            preview +
            '<a class="text-blue-300 hover:text-blue-200 truncate flex-1" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + label + '</a>' +
            (isLocal && link.id ? '<button type="button" class="wf-ticket-delete-link text-red-400 hover:text-red-300 px-1" data-link-id="' + esc(link.id) + '" title="Delete link">&times;</button>' : "") +
            '</div>';
    }

    function projectNameById(projectId) {
        if (!projectId) return "";
        var match = (workflowLinkable.projects || []).filter(function (project) {
            return String(project.id) === String(projectId);
        })[0];
        return match ? (match.name || ("Project #" + projectId)) : ("Project #" + projectId);
    }

    function currentWorkflowBoardOption() {
        var select = document.getElementById("wf-board-select");
        var value = select ? select.value : "";
        return (workflowBoardOptions || []).filter(function (opt) { return opt.value === value; })[0] || null;
    }

    function workflowDatabaseBoardForProject(projectId) {
        projectId = projectId ? String(projectId) : "";
        if (!projectId) return null;
        return (workflowDatabaseBoards || []).filter(function (board) {
            return board && board.default_project_id && String(board.default_project_id) === projectId;
        })[0] || null;
    }

    function optionHtml(items, selectedId, labelKey) {
        var html = '<option value="">None</option>';
        (items || []).forEach(function (item) {
            var label = item[labelKey] || item.title || item.name || ("#" + item.id);
            html += '<option value="' + esc(String(item.id)) + '"' + (String(item.id) === String(selectedId || "") ? " selected" : "") + '>' + esc(label) + '</option>';
        });
        return html;
    }

    function lastItems(items, limit) {
        if (!Array.isArray(items)) return [];
        return items.slice(Math.max(0, items.length - limit));
    }

    function renderUiTasteControls(packet, run, screenshots) {
        run = run || {};
        screenshots = Array.isArray(screenshots) ? screenshots : [];
        var workflowId = run.workflow_id || currentWorkflowId || "";
        var runId = run.id || "";
        if (!workflowId || !runId) return "";
        var metadata = {
            ticket_id: run.ticket_id || null,
            board_id: run.board_id || null,
            project_id: run.project_id || null,
            execution_session_id: run.execution_session_id || null
        };
        var screenshotAttr = esc(screenshots.join("\n"));
        var metaAttr = esc(JSON.stringify(metadata));
        return '' +
            '<div class="mt-2 flex flex-wrap items-center gap-1.5" data-testid="wf-ui-taste-controls" data-screenshot-paths="' + screenshotAttr + '" data-ui-feedback-meta="' + metaAttr + '">' +
                '<span class="text-[11px] text-gray-500 mr-1">Taste</span>' +
                '<button type="button" class="wf-ui-feedback-btn px-1.5 py-0.5 rounded border border-green-500/30 bg-green-500/10 text-[11px] text-green-200 hover:bg-green-500/20" data-workflow-id="' + esc(workflowId) + '" data-run-id="' + esc(runId) + '" data-ui-feedback-label="approved">Approve</button>' +
                '<button type="button" class="wf-ui-feedback-btn px-1.5 py-0.5 rounded border border-green-500/30 bg-green-500/10 text-[11px] text-green-200 hover:bg-green-500/20" data-workflow-id="' + esc(workflowId) + '" data-run-id="' + esc(runId) + '" data-ui-feedback-label="approved" data-ui-save-baseline="true">Approve + baseline</button>' +
                '<button type="button" class="wf-ui-feedback-btn px-1.5 py-0.5 rounded border border-red-500/30 bg-red-500/10 text-[11px] text-red-200 hover:bg-red-500/20" data-workflow-id="' + esc(workflowId) + '" data-run-id="' + esc(runId) + '" data-ui-feedback-label="spacing_off">Spacing</button>' +
                '<button type="button" class="wf-ui-feedback-btn px-1.5 py-0.5 rounded border border-red-500/30 bg-red-500/10 text-[11px] text-red-200 hover:bg-red-500/20" data-workflow-id="' + esc(workflowId) + '" data-run-id="' + esc(runId) + '" data-ui-feedback-label="flow_bad">Flow</button>' +
                '<button type="button" class="wf-ui-feedback-btn px-1.5 py-0.5 rounded border border-red-500/30 bg-red-500/10 text-[11px] text-red-200 hover:bg-red-500/20" data-workflow-id="' + esc(workflowId) + '" data-run-id="' + esc(runId) + '" data-ui-feedback-label="hierarchy_unclear">Hierarchy</button>' +
                '<button type="button" class="wf-ui-feedback-btn px-1.5 py-0.5 rounded border border-red-500/30 bg-red-500/10 text-[11px] text-red-200 hover:bg-red-500/20" data-workflow-id="' + esc(workflowId) + '" data-run-id="' + esc(runId) + '" data-ui-feedback-label="inconsistent_styling">Style</button>' +
                '<button type="button" class="wf-ui-feedback-btn px-1.5 py-0.5 rounded border border-red-500/30 bg-red-500/10 text-[11px] text-red-200 hover:bg-red-500/20" data-workflow-id="' + esc(workflowId) + '" data-run-id="' + esc(runId) + '" data-ui-feedback-label="too_many_clicks">Clicks</button>' +
            '</div>';
    }

    function closeUiTasteFeedbackModal() {
        var modal = document.getElementById("wf-ui-feedback-modal");
        if (modal) {
            modal.classList.add("hidden");
            modal.classList.remove("flex");
        }
        pendingUiTasteFeedback = null;
    }

    function ensureUiTasteFeedbackModal() {
        var existing = document.getElementById("wf-ui-feedback-modal");
        if (existing) return existing;
        var shell = document.createElement("div");
        shell.id = "wf-ui-feedback-modal";
        shell.className = "hidden fixed inset-0 z-[100] items-center justify-center bg-black/70 p-4";
        shell.setAttribute("role", "dialog");
        shell.setAttribute("aria-modal", "true");
        shell.setAttribute("aria-labelledby", "wf-ui-feedback-title");
        shell.innerHTML = '' +
            '<div class="w-full max-w-lg rounded-xl border border-white/15 bg-[#111936] shadow-2xl">' +
                '<div class="flex items-center justify-between border-b border-white/10 px-4 py-3">' +
                    '<h3 id="wf-ui-feedback-title" class="text-sm font-semibold text-white">Teach interface standard</h3>' +
                    '<button type="button" id="wf-ui-feedback-close" class="text-xl leading-none text-gray-400 hover:text-white" aria-label="Close feedback dialog">&times;</button>' +
                '</div>' +
                '<div class="space-y-3 p-4">' +
                    '<p id="wf-ui-feedback-help" class="text-xs text-gray-400"></p>' +
                    '<label class="block text-xs text-gray-300" for="wf-ui-feedback-reason">What should this and future projects learn?</label>' +
                    '<textarea id="wf-ui-feedback-reason" rows="5" class="w-full rounded-md border border-white/15 bg-[#0d1333] px-3 py-2 text-sm text-white outline-none focus:border-[#f97316]" placeholder="Describe the reusable interface standard, not only this one symptom."></textarea>' +
                    '<div id="wf-ui-feedback-baseline-fields" class="hidden grid gap-2 sm:grid-cols-2">' +
                        '<label class="text-xs text-gray-300">Baseline name<input id="wf-ui-feedback-baseline-name" class="mt-1 w-full rounded border border-white/15 bg-[#0d1333] px-2 py-1.5 text-sm text-white" value="Approved UI"></label>' +
                        '<label class="text-xs text-gray-300">Screen name<input id="wf-ui-feedback-screen-name" class="mt-1 w-full rounded border border-white/15 bg-[#0d1333] px-2 py-1.5 text-sm text-white"></label>' +
                    '</div>' +
                    '<p id="wf-ui-feedback-error" class="hidden text-xs text-red-300"></p>' +
                '</div>' +
                '<div class="flex justify-end gap-2 border-t border-white/10 px-4 py-3">' +
                    '<button type="button" id="wf-ui-feedback-cancel" class="rounded border border-white/20 px-3 py-1.5 text-xs text-gray-300 hover:bg-white/10">Cancel</button>' +
                    '<button type="button" id="wf-ui-feedback-save" class="rounded bg-[#f97316] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#ea580c]">Save standard</button>' +
                '</div>' +
            '</div>';
        document.body.appendChild(shell);
        document.getElementById("wf-ui-feedback-close").onclick = closeUiTasteFeedbackModal;
        document.getElementById("wf-ui-feedback-cancel").onclick = closeUiTasteFeedbackModal;
        shell.addEventListener("click", function (evt) {
            if (evt.target === shell) closeUiTasteFeedbackModal();
        });
        document.getElementById("wf-ui-feedback-save").onclick = submitUiTasteFeedbackFromModal;
        return shell;
    }

    function submitUiTasteFeedback(button) {
        if (!button) return;
        var workflowId = button.dataset.workflowId || currentWorkflowId;
        var runId = button.dataset.runId || "";
        var label = button.dataset.uiFeedbackLabel || "";
        if (!workflowId || !runId || !label) return;
        var wrap = button.closest ? button.closest("[data-testid='wf-ui-taste-controls']") : null;
        var screenshotPaths = wrap && wrap.dataset.screenshotPaths ? wrap.dataset.screenshotPaths.split("\n").filter(Boolean) : [];
        var metadata = {};
        if (wrap && wrap.dataset.uiFeedbackMeta) {
            try { metadata = JSON.parse(wrap.dataset.uiFeedbackMeta) || {}; } catch (e) { metadata = {}; }
        }
        var saveAsBaseline = button.dataset.uiSaveBaseline === "true";
        pendingUiTasteFeedback = {
            button: button,
            workflowId: workflowId,
            runId: runId,
            label: label,
            metadata: metadata,
            screenshotPaths: screenshotPaths,
            saveAsBaseline: saveAsBaseline
        };
        var modal = ensureUiTasteFeedbackModal();
        var reasonEl = document.getElementById("wf-ui-feedback-reason");
        var helpEl = document.getElementById("wf-ui-feedback-help");
        var baselineFields = document.getElementById("wf-ui-feedback-baseline-fields");
        var screenName = document.getElementById("wf-ui-feedback-screen-name");
        var errorEl = document.getElementById("wf-ui-feedback-error");
        if (reasonEl) reasonEl.value = "";
        if (helpEl) helpEl.textContent = label === "approved"
            ? "Describe what worked so it can become a reusable standard."
            : "Explain the reusable principle that should prevent this problem in future projects.";
        if (baselineFields) baselineFields.classList.toggle("hidden", !saveAsBaseline);
        if (screenName) screenName.value = "Run " + runId;
        if (errorEl) errorEl.classList.add("hidden");
        modal.classList.remove("hidden");
        modal.classList.add("flex");
        if (reasonEl) reasonEl.focus();
    }

    function submitUiTasteFeedbackFromModal() {
        var pending = pendingUiTasteFeedback;
        if (!pending) return;
        var reasonEl = document.getElementById("wf-ui-feedback-reason");
        var reason = reasonEl ? reasonEl.value.trim() : "";
        var errorEl = document.getElementById("wf-ui-feedback-error");
        if (!reason) {
            if (errorEl) {
                errorEl.textContent = "Describe the reusable standard before saving.";
                errorEl.classList.remove("hidden");
            }
            if (reasonEl) reasonEl.focus();
            return;
        }
        var saveButton = document.getElementById("wf-ui-feedback-save");
        var baselineNameEl = document.getElementById("wf-ui-feedback-baseline-name");
        var screenNameEl = document.getElementById("wf-ui-feedback-screen-name");
        if (saveButton) saveButton.disabled = true;
        if (pending.button) pending.button.disabled = true;
        api("POST", "/workflows/" + pending.workflowId + "/runs/" + pending.runId + "/ui-feedback", {
            label: pending.label,
            reason: reason,
            ticket_id: pending.metadata.ticket_id || null,
            board_id: pending.metadata.board_id || null,
            project_id: pending.metadata.project_id || null,
            execution_session_id: pending.metadata.execution_session_id || null,
            screenshot_paths: pending.screenshotPaths,
            save_as_visual_baseline: pending.saveAsBaseline,
            visual_baseline_name: pending.saveAsBaseline && baselineNameEl ? baselineNameEl.value.trim() || "Approved UI" : null,
            baseline_screen_name: pending.saveAsBaseline && screenNameEl ? screenNameEl.value.trim() || ("Run " + pending.runId) : null
        })
            .then(function (data) {
                snack(workflowFeedbackText(data, "UI feedback recorded"));
                loadOrchestratorTimeline({ quiet: true });
                closeUiTasteFeedbackModal();
            })
            .catch(function (e) {
                snack(workflowErrorText(e, "Failed to record UI feedback"), "error");
            })
            .finally(function () {
                if (saveButton) saveButton.disabled = false;
                if (pending.button) pending.button.disabled = false;
            });
    }

    function renderRunPacketEvidence(packet, run) {
        if (!packet || typeof packet !== "object") return "";
        var artifacts = packet.artifacts || {};
        var execution = packet.execution || {};
        var audit = packet.audit || {};
        var actionTrace = lastItems(execution.action_trace, 4);
        var validations = lastItems(execution.validation_snapshots, 4);
        var screenshots = lastItems(artifacts.screenshots, 3);
        var logs = lastItems(artifacts.logs, 3);
        var patches = lastItems(artifacts.diffs_or_patches, 3);
        var links = lastItems(artifacts.links, 3);
        var hasEvidence = packet.summary || audit.final_verdict || actionTrace.length || validations.length || screenshots.length || logs.length || patches.length || links.length;
        if (!hasEvidence) return "";

        var html = '<div class="wf-run-evidence mt-2 pt-2 border-t border-white/10" data-testid="wf-run-evidence">';
        html += '<div class="flex flex-wrap items-center gap-2 text-[11px]">';
        if (packet.summary) html += '<span class="text-gray-300">' + esc(packet.summary) + '</span>';
        if (audit.final_verdict) html += '<span class="px-1.5 py-0.5 rounded bg-white/10 text-gray-200">Verdict: ' + esc(audit.final_verdict) + '</span>';
        html += '</div>';

        if (actionTrace.length) {
            html += '<div class="mt-2" data-testid="wf-run-actions"><p class="text-[11px] text-gray-500 mb-1">Actions</p>';
            actionTrace.forEach(function (item) {
                var desc = item.description || "";
                var result = item.result ? " -> " + item.result : "";
                html += '<div class="text-[11px] text-gray-300 truncate">• ' + esc(item.action_type || "action") + ': ' + esc(desc + result) + '</div>';
            });
            html += '</div>';
        }

        if (validations.length) {
            html += '<div class="mt-2" data-testid="wf-run-validations"><p class="text-[11px] text-gray-500 mb-1">Validation</p>';
            validations.forEach(function (item) {
                var verdict = item.verdict || (item.verified_passed ? "pass" : "fail");
                var cls = verdict === "pass" ? "text-green-300" : "text-red-300";
                html += '<div class="text-[11px] text-gray-300 truncate"><span class="' + cls + '">' + esc(verdict) + '</span> ';
                html += '<span class="text-gray-500">(' + esc(item.validation_type || "none") + ')</span>';
                if (item.expected) html += ' ' + esc(item.expected);
                html += '</div>';
            });
            html += '</div>';
        }
        var artifactGroups = [
            ["Screenshots", screenshots],
            ["Logs", logs],
            ["Patches", patches],
            ["Links", links],
        ].filter(function (pair) { return pair[1].length; });
        if (artifactGroups.length) {
            html += '<div class="mt-2 grid grid-cols-1 md:grid-cols-2 gap-1" data-testid="wf-run-artifacts">';
            artifactGroups.forEach(function (pair) {
                html += '<div><span class="text-[11px] text-gray-500">' + pair[0] + ':</span> ';
                html += pair[1].map(function (value) {
                    return '<span class="text-[11px] text-blue-300 break-all">' + esc(value) + '</span>';
                }).join('<span class="text-gray-600">, </span>');
                html += '</div>';
            });
            html += '</div>';
        }
        html += renderUiTasteControls(packet, run, screenshots);
        html += '</div>';
        return html;
    }

    function snack(msg, type) {
        type = type || "success";
        var old = document.getElementById("wf-snackbar");
        if (old) old.remove();
        var el = document.createElement("div");
        el.id = "wf-snackbar";
        el.className = "fixed bottom-6 left-1/2 -translate-x-1/2 px-5 py-3 rounded-lg shadow-lg text-white font-medium text-sm transition-opacity duration-300 " +
            (type === "error" ? "bg-red-600" : "bg-green-600");
        el.style.zIndex = "2147483647";
        el.textContent = msg;
        document.body.appendChild(el);
        setTimeout(function () { el.style.opacity = "0"; setTimeout(function () { el.remove(); }, 300); }, 3000);
    }

    function workflowFeedbackText(data, fallback) {
        if (!data || typeof data !== "object") return fallback || "Workflow updated";
        var msg = data.message || data.detail || fallback || "Workflow updated";
        if (data.next_action) msg += " " + data.next_action;
        return msg;
    }

    function workflowErrorText(err, fallback) {
        var data = err && err.workflowDetail;
        if (data && typeof data === "object") return workflowFeedbackText(data, fallback || "Workflow failed");
        return (err && err.message) || fallback || "Workflow failed";
    }

    function showConfirmModal(opts) {
        opts = opts || {};
        opts.danger = opts.danger !== false;
        if (window.DecisionsAPI && typeof window.DecisionsAPI.confirm === "function") {
            window.DecisionsAPI.confirm(opts);
            return;
        }
    }

    function isTypingTarget(target) {
        if (!target) return false;
        var tag = (target.tagName || "").toUpperCase();
        if (target.isContentEditable) return true;
        if (tag === "TEXTAREA") return true;
        if (tag === "SELECT") return true;
        if (tag !== "INPUT") return false;
        var t = (target.type || "text").toLowerCase();
        // Treat text-like inputs as typing contexts.
        if (t === "button" || t === "submit" || t === "checkbox" || t === "radio" || t === "range" || t === "color" || t === "file") {
            return false;
        }
        return true;
    }

    function showInputModal(opts) {
        opts = opts || {};
        var title = opts.title || "Input";
        var message = opts.message || "";
        var placeholder = opts.placeholder || "";
        var confirmLabel = opts.confirmLabel || "Submit";
        var initialValue = opts.initialValue || "";
        var onConfirm = opts.onConfirm || function () {};

        var existing = document.getElementById("wf-input-modal");
        if (existing) existing.remove();
        var html = '' +
            '<div id="wf-input-modal" class="fixed inset-0 z-[10000] flex items-center justify-center bg-black/60">' +
                '<div class="w-full max-w-xl mx-4 bg-[#1a1f3a] border border-white/20 rounded-xl p-4 shadow-2xl">' +
                    '<h3 class="text-white text-sm font-semibold mb-2">' + esc(title) + '</h3>' +
                    '<p class="text-sm text-gray-300 mb-3">' + esc(message) + '</p>' +
                    '<textarea class="wf-input-textarea w-full min-h-[120px] px-3 py-2 bg-[#152054] border border-white/20 rounded text-white text-sm placeholder-gray-500 resize-y" placeholder="' + esc(placeholder) + '">' + esc(initialValue) + '</textarea>' +
                    '<div class="mt-4 flex items-center justify-end gap-2">' +
                        '<button type="button" class="wf-input-cancel px-3 py-1.5 rounded border border-white/20 text-gray-300 text-xs hover:bg-white/10">Cancel</button>' +
                        '<button type="button" class="wf-input-ok px-3 py-1.5 rounded bg-[#f97316] text-white text-xs font-medium hover:bg-[#ea580c]">' + esc(confirmLabel) + '</button>' +
                    '</div>' +
                '</div>' +
            '</div>';
        document.body.insertAdjacentHTML("beforeend", html);
        var modal = document.getElementById("wf-input-modal");
        if (!modal) return;
        var textarea = modal.querySelector(".wf-input-textarea");
        function closeModal() { modal.remove(); }
        modal.addEventListener("click", function (evt) {
            if (evt.target === modal) closeModal();
        });
        var cancelBtn = modal.querySelector(".wf-input-cancel");
        var okBtn = modal.querySelector(".wf-input-ok");
        if (cancelBtn) cancelBtn.addEventListener("click", closeModal);
        if (okBtn) okBtn.addEventListener("click", function () {
            var value = textarea ? textarea.value : "";
            closeModal();
            onConfirm(value);
        });
        if (textarea) {
            textarea.focus();
            textarea.selectionStart = textarea.selectionEnd = textarea.value.length;
        }
    }

    function openWorkflowTicketModal(ticket, context) {
        ticket = ticket || {};
        context = context || {};
        var modal = document.getElementById("kb-ticket-modal");
        if (!modal) return;
        workflowTicketModalDetailsHeight = 0;
        var title = ticket.title || ticket.name || "Untitled ticket";
        var description = ticketTextValue(ticket.description || ticket.desc || "");
        var todos = Array.isArray(ticket.todos) ? ticket.todos : [];
        var links = Array.isArray(ticket.links) ? ticket.links : [];
        var files = Array.isArray(ticket.files) ? ticket.files : [];
        var media = Array.isArray(ticket.media) ? ticket.media : [];
        var isLocal = !!(ticket.id && (!context.selected || !context.selected.source || context.selected.source === "database"));
        var sourceName = String(ticket.external_source || ticket.source_provider || "").trim().toLowerCase();
        var sourceUrl = String(ticket.external_url || ticket.source_url || ticket.url || "").trim();
        var canDeleteTicket = isLocal && !sourceName;
        workflowTicketModalState = {
            ticket: ticket,
            context: context,
            isLocal: isLocal,
            canDelete: canDeleteTicket,
            boardValue: context.selected && context.selected.value ? context.selected.value : ""
        };
        document.getElementById("kb-modal-title").textContent = title;
        document.getElementById("kb-modal-ticket-title").value = title;
        document.getElementById("kb-modal-ticket-desc").value = description;
        document.getElementById("kb-modal-ticket-estimate").value = ticket.time_estimate || "";
        document.getElementById("kb-modal-ticket-duration").value = ticket.time_spent || "";
        document.getElementById("kb-modal-ticket-complexity").value = ticket.complexity || "medium";
        document.querySelectorAll("#kb-modal-priority-btns button").forEach(function (btn) {
            var active = (btn.dataset.pri || "") === (ticket.priority || "medium");
            btn.classList.toggle("bg-[#f97316]", active);
            btn.classList.toggle("text-white", active);
            btn.classList.toggle("text-gray-400", !active);
        });
        ["kb-modal-ticket-title", "kb-modal-ticket-desc", "kb-modal-ticket-estimate", "kb-modal-ticket-duration", "kb-modal-ticket-complexity"].forEach(function (id) {
            var el = document.getElementById(id);
            if (!el) return;
            el.disabled = !isLocal && id === "kb-modal-ticket-complexity";
            el.readOnly = !isLocal && id !== "kb-modal-ticket-complexity";
            el.classList.toggle("opacity-60", !isLocal);
        });
        document.getElementById("kb-modal-save").classList.toggle("hidden", !isLocal);
        document.getElementById("kb-modal-delete").classList.toggle("hidden", !canDeleteTicket);
        document.getElementById("kb-modal-upload-btn").classList.toggle("hidden", !isLocal);
        document.getElementById("kb-modal-add-link").classList.toggle("hidden", !isLocal);
        document.getElementById("kb-modal-add-todo").classList.toggle("hidden", !isLocal);
        var urlLink = document.getElementById("kb-modal-url-link");
        if (urlLink) {
            urlLink.classList.toggle("hidden", !sourceUrl);
            urlLink.href = sourceUrl || "#";
            urlLink.innerHTML = '<img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAAi0lEQVR42u3WQQqDQBAAwXlFPprXe0quQVRyCGjsKvDoQo/u6gwAAMCJlufj9YsrP4T8m5DfDvkzIX8wGoAt4BD0GfQj5Ff45vFH9yTij+7NxO+tkYrfWisXv14zGf+5djY+/eTFixcvXrx48eLFixcvXvzVBjB3lY7/ZghTkY7fGsJUpeMBAAD+zRvbrtesCjwpyAAAAABJRU5ErkJggg==" alt="" aria-hidden="true">';
            var sourceLabel = sourceName ? ("Open " + sourceName + " ticket") : "Open source ticket";
            urlLink.title = sourceLabel;
            urlLink.setAttribute("aria-label", sourceLabel);
        }
        document.getElementById("kb-modal-links").innerHTML = links.length ? links.map(function (link) {
            return ticketModalLinkRow(link, isLocal);
        }).join("") : '<p class="text-xs text-gray-500 italic">No links</p>';
        document.getElementById("kb-modal-files").innerHTML = files.concat(media).length ? files.concat(media).map(function (file) {
            var url = file.url || file.thumbnail || "";
            var label = esc(file.filename || file.name || url || "File");
            var link = url ? '<a class="text-blue-300 hover:text-blue-200 truncate flex-1" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + label + '</a>' : '<span class="text-gray-300 truncate flex-1">' + label + '</span>';
            return '<div class="flex items-center gap-2 text-xs rounded border border-white/10 bg-[#152054]/70 px-2 py-1.5">' + link +
                (isLocal && file.id ? '<button type="button" class="wf-ticket-delete-file text-red-400 hover:text-red-300 px-1" data-file-id="' + esc(file.id) + '" title="Delete file">&times;</button>' : "") +
                '</div>';
        }).join("") : '<p class="text-xs text-gray-500 italic">No attachments</p>';
        document.getElementById("kb-modal-todos").innerHTML = todos.length ? todos.map(function (todo) {
            return '<div class="flex items-center gap-2 text-xs rounded border border-white/10 bg-[#152054]/70 px-2 py-1.5">' +
                '<input type="checkbox" class="wf-ticket-toggle-todo accent-[#f97316]" data-todo-id="' + esc(todo.id || "") + '" ' + (todo.done ? "checked" : "") + (isLocal ? "" : " disabled") + '>' +
                '<span class="flex-1 ' + (todo.done ? "line-through text-gray-500" : "text-gray-300") + '">' + esc(todo.text || todo.name || "") + '</span>' +
                (isLocal && todo.id ? '<button type="button" class="wf-ticket-delete-todo text-red-400 hover:text-red-300 px-1" data-todo-id="' + esc(todo.id) + '" title="Delete to-do">&times;</button>' : "") +
                '</div>';
        }).join("") : '<p class="text-xs text-gray-500 italic">No tasks</p>';
        var auditSummary = document.getElementById("kb-modal-audit-summary");
        var auditRuns = document.getElementById("kb-modal-audit-runs");
        var auditEntries = document.getElementById("kb-modal-audit-entries");
        if (auditSummary) {
            auditSummary.innerHTML = '<div class="p-2 bg-[#152054] border border-white/10 rounded"><div class="text-[11px] text-gray-400">Report</div><div class="text-sm text-white">' + (ticket.audit_entries && ticket.audit_entries.length ? esc(String(ticket.audit_entries.length)) : "0") + '</div></div>';
        }
        if (auditRuns) {
            auditRuns.innerHTML = '<div class="text-xs text-gray-500">No run report loaded here.</div>';
        }
        if (auditEntries) {
            auditEntries.innerHTML = (ticket.audit_entries || []).map(function (entry) {
                return '<div class="p-2 bg-[#152054] border border-white/10 rounded text-xs text-gray-300">' + esc(entry.summary || entry.status || "Audit entry") + '</div>';
            }).join("") || '<div class="text-xs text-gray-500">No audit entries yet.</div>';
        }
        bindWorkflowTicketModalDynamicControls();
        switchWorkflowTicketTab("details");
        modal.classList.remove("hidden");
        requestAnimationFrame(function () { syncWorkflowTicketModalHeights(); });
    }

    function openWorkflowBoardTicket(key) {
        var item = workflowBoardTicketByKey[key];
        if (!item || !item.ticket) return;
        if (item.selected && item.selected.source === "database" && item.ticket.id != null) {
            api("GET", "/tickets/tickets/" + encodeURIComponent(item.ticket.id))
                .then(function (ticket) { openWorkflowTicketModal(ticket, item); })
                .catch(function () { openWorkflowTicketModal(item.ticket, item); });
            return;
        }
        openWorkflowTicketModal(item.ticket, item);
    }

    function switchWorkflowTicketTab(tab) {
        document.querySelectorAll(".kb-tm-tab").forEach(function (btn) {
            var active = btn.dataset.ttab === tab;
            btn.classList.toggle("active", active);
            btn.classList.toggle("text-white", active);
            btn.classList.toggle("text-gray-400", !active);
            btn.classList.toggle("border-[#f97316]", active);
            btn.classList.toggle("border-transparent", !active);
        });
        document.querySelectorAll(".kb-tm-pane").forEach(function (pane) { pane.classList.add("hidden"); });
        var target = document.getElementById("kb-tm-tab-" + tab);
        if (target) target.classList.remove("hidden");
        requestAnimationFrame(function () { syncWorkflowTicketModalHeights(); });
    }

    function syncWorkflowTicketModalHeights() {
        var modal = document.getElementById("kb-ticket-modal");
        if (!modal) return;
        var body = modal.querySelector(".kb-ticket-modal-body");
        if (!body) return;
        var details = modal.querySelector("#kb-tm-tab-details");
        if (!details) return;
        var wasHidden = details.classList.contains("hidden");
        if (wasHidden) details.classList.remove("hidden");
        var height = details.scrollHeight;
        if (wasHidden) details.classList.add("hidden");
        if (!height && workflowTicketModalDetailsHeight) {
            height = workflowTicketModalDetailsHeight;
        }
        if (!height) return;
        workflowTicketModalDetailsHeight = height;
        body.style.height = height + "px";
        body.style.minHeight = height + "px";
        body.style.maxHeight = height + "px";
        modal.querySelectorAll(".kb-tm-pane").forEach(function (pane) {
            pane.style.height = height + "px";
            pane.style.minHeight = height + "px";
            pane.style.maxHeight = height + "px";
            pane.style.overflowY = "auto";
        });
    }

    function closeWorkflowTicketModal() {
        var modal = document.getElementById("kb-ticket-modal");
        if (modal) modal.classList.add("hidden");
        workflowTicketModalState = null;
    }

    function currentWorkflowModalTicketId() {
        return workflowTicketModalState && workflowTicketModalState.ticket ? workflowTicketModalState.ticket.id : null;
    }

    function reloadWorkflowTicketModal() {
        var ticketId = currentWorkflowModalTicketId();
        if (!ticketId) return Promise.resolve();
        return api("GET", "/tickets/tickets/" + encodeURIComponent(ticketId))
            .then(function (ticket) {
                openWorkflowTicketModal(ticket, workflowTicketModalState ? workflowTicketModalState.context : {});
                loadWorkflowTicketQueue();
                if (workflowTicketModalState && workflowTicketModalState.boardValue) {
                    loadWorkflowBoardTickets(workflowTicketModalState.boardValue);
                }
            });
    }

    function addWorkflowTicketLink() {
        var ticketId = currentWorkflowModalTicketId();
        if (!ticketId || !workflowTicketModalState || !workflowTicketModalState.isLocal) return;
        var titleEl = document.getElementById("kb-modal-link-title");
        var urlEl = document.getElementById("kb-modal-link-url");
        var title = titleEl ? titleEl.value.trim() : "";
        var url = urlEl ? urlEl.value.trim() : "";
        if (!title || !url) {
            snack("Title and URL required", "error");
            return;
        }
        api("POST", "/tickets/tickets/" + encodeURIComponent(ticketId) + "/links", { title: title, url: url })
            .then(function () {
                if (titleEl) titleEl.value = "";
                if (urlEl) urlEl.value = "";
                snack("Link saved");
                return reloadWorkflowTicketModal();
            })
            .catch(function (e) { snack(e.message || "Failed to save link", "error"); });
    }

    function addWorkflowTicketTodo() {
        var ticketId = currentWorkflowModalTicketId();
        if (!ticketId || !workflowTicketModalState || !workflowTicketModalState.isLocal) return;
        var input = document.getElementById("kb-modal-todo-input");
        var text = input ? input.value.trim() : "";
        if (!text) return;
        api("POST", "/tickets/tickets/" + encodeURIComponent(ticketId) + "/todos", { text: text })
            .then(function () {
                if (input) input.value = "";
                snack("To-do added");
                return reloadWorkflowTicketModal();
            })
            .catch(function (e) { snack(e.message || "Failed to add to-do", "error"); });
    }

    function uploadWorkflowTicketFiles(fileList) {
        var ticketId = currentWorkflowModalTicketId();
        if (!ticketId || !workflowTicketModalState || !workflowTicketModalState.isLocal || !fileList || !fileList.length) return;
        var uploads = [];
        Array.prototype.forEach.call(fileList, function (file) {
            var form = new FormData();
            form.append("file", file);
            uploads.push(fetch(API + "/tickets/tickets/" + encodeURIComponent(ticketId) + "/files", { method: "POST", body: form }).then(function (r) {
                if (!r.ok) throw new Error("Upload failed");
                return r.json();
            }));
        });
        Promise.all(uploads)
            .then(function () { snack("Files uploaded"); return reloadWorkflowTicketModal(); })
            .catch(function (e) { snack(e.message || "Upload failed", "error"); });
    }

    function bindWorkflowTicketModalDynamicControls() {
        var ticketId = currentWorkflowModalTicketId();
        if (!ticketId || !workflowTicketModalState || !workflowTicketModalState.isLocal) return;
        document.querySelectorAll(".wf-ticket-delete-link").forEach(function (btn) {
            btn.addEventListener("click", function () {
                api("DELETE", "/tickets/tickets/" + encodeURIComponent(ticketId) + "/links/" + encodeURIComponent(btn.dataset.linkId || ""))
                    .then(reloadWorkflowTicketModal)
                    .catch(function (e) { snack(e.message || "Failed to delete link", "error"); });
            });
        });
        document.querySelectorAll(".wf-ticket-delete-file").forEach(function (btn) {
            btn.addEventListener("click", function () {
                api("DELETE", "/tickets/tickets/" + encodeURIComponent(ticketId) + "/files/" + encodeURIComponent(btn.dataset.fileId || ""))
                    .then(reloadWorkflowTicketModal)
                    .catch(function (e) { snack(e.message || "Failed to delete file", "error"); });
            });
        });
        document.querySelectorAll(".wf-ticket-toggle-todo").forEach(function (input) {
            input.addEventListener("change", function () {
                api("PUT", "/tickets/tickets/" + encodeURIComponent(ticketId) + "/todos/" + encodeURIComponent(input.dataset.todoId || ""), { done: input.checked })
                    .then(reloadWorkflowTicketModal)
                    .catch(function (e) { snack(e.message || "Failed to update to-do", "error"); });
            });
        });
        document.querySelectorAll(".wf-ticket-delete-todo").forEach(function (btn) {
            btn.addEventListener("click", function () {
                api("DELETE", "/tickets/tickets/" + encodeURIComponent(ticketId) + "/todos/" + encodeURIComponent(btn.dataset.todoId || ""))
                    .then(reloadWorkflowTicketModal)
                    .catch(function (e) { snack(e.message || "Failed to delete to-do", "error"); });
            });
        });
    }

    // Complexity routing pickers/save live in /static/shared/js/workflow_exec_routing.js
    // (shared with Settings > LLMs). Thin wrappers keep the original function names.
    var WORKFLOW_CLI_BACKEND_ORDER = {
        codex: 0,
        claude_code: 1,
        opencode: 2,
        kilocode: 3,
        pi: 99
    };
    var _wfExecRoutingKitInstance = null;
    function _wfExecKit() {
        if (!_wfExecRoutingKitInstance) {
            _wfExecRoutingKitInstance = window.WorkflowExecRoutingKit.create({
                api: function (m, p, b) { return api(m, p, b); },
                esc: esc,
                projectId: function () { return workflowBoardProjectId(); },
                backendReady: function (b) { return workflowCliBackendWorkflowReady(b); },
                onRoutingChanged: function (root) { return refreshWorkflowConfigExecutorPills(root); },
                activeBackend: function () { return typeof workflowCliActiveBackend === "function" ? workflowCliActiveBackend() : ""; }
            });
        }
        return _wfExecRoutingKitInstance;
    }
    function workflowExecBackendIsIde() { return _wfExecKit().workflowExecBackendIsIde.apply(null, arguments); }
    function workflowExecNormalizeCliBackend() { return _wfExecKit().workflowExecNormalizeCliBackend.apply(null, arguments); }
    function workflowExecRouteLevels() { return _wfExecKit().workflowExecRouteLevels.apply(null, arguments); }
    function workflowCliBackendLabel() { return _wfExecKit().workflowCliBackendLabel.apply(null, arguments); }
    function workflowExecRoutePrefix() { return _wfExecKit().workflowExecRoutePrefix.apply(null, arguments); }
    function workflowExecRouteEl() { return _wfExecKit().workflowExecRouteEl.apply(null, arguments); }
    function workflowExecRouteModelLabel() { return _wfExecKit().workflowExecRouteModelLabel.apply(null, arguments); }
    function workflowExecRouteModelValue() { return _wfExecKit().workflowExecRouteModelValue.apply(null, arguments); }
    function cliModelGroupsFromList() { return _wfExecKit().cliModelGroupsFromList.apply(null, arguments); }
    function appendCliModelOption() { return _wfExecKit().appendCliModelOption.apply(null, arguments); }
    function populateCliModelSelect() { return _wfExecKit().populateCliModelSelect.apply(null, arguments); }
    function selectedCliModelProvider() { return _wfExecKit().selectedCliModelProvider.apply(null, arguments); }
    function workflowStepBackendOptionsHtml() { return _wfExecKit().workflowStepBackendOptionsHtml.apply(null, arguments); }
    function loadStepCliModels() { return _wfExecKit().loadStepCliModels.apply(null, arguments); }
    function providerForCliModelBackend() { return _wfExecKit().providerForCliModelBackend.apply(null, arguments); }
    function workflowExecRouteBackendOptionsHtml() { return _wfExecKit().workflowExecRouteBackendOptionsHtml.apply(null, arguments); }
    function workflowExecCliBackendOptionsHtml() { return _wfExecKit().workflowExecCliBackendOptionsHtml.apply(null, arguments); }
    function workflowExecRouteHtml() { return _wfExecKit().workflowExecRouteHtml.apply(null, arguments); }
    function updateWorkflowExecBackendSelects() { return _wfExecKit().updateWorkflowExecBackendSelects.apply(null, arguments); }
    function updateWorkflowExecFallbackVisibility() { return _wfExecKit().updateWorkflowExecFallbackVisibility.apply(null, arguments); }
    function updateWorkflowExecCodexPrefVisibility() { return _wfExecKit().updateWorkflowExecCodexPrefVisibility.apply(null, arguments); }
    function toggleWorkflowExecCodexPrefPanel() { return _wfExecKit().toggleWorkflowExecCodexPrefPanel.apply(null, arguments); }
    function workflowExecModelsSourceIsVerified() { return _wfExecKit().workflowExecModelsSourceIsVerified.apply(null, arguments); }
    function setWorkflowExecRouteModelHint() { return _wfExecKit().setWorkflowExecRouteModelHint.apply(null, arguments); }
    function setWorkflowExecRouteIdeModelSelect() { return _wfExecKit().setWorkflowExecRouteIdeModelSelect.apply(null, arguments); }
    function loadWorkflowExecRouteModels() { return _wfExecKit().loadWorkflowExecRouteModels.apply(null, arguments); }
    function loadWorkflowExecRouteFallbackModels() { return _wfExecKit().loadWorkflowExecRouteFallbackModels.apply(null, arguments); }
    function populateWorkflowExecRouting() { return _wfExecKit().populateWorkflowExecRouting.apply(null, arguments); }
    function collectWorkflowExecRouting() { return _wfExecKit().collectWorkflowExecRouting.apply(null, arguments); }
    function bindWorkflowExecRoutingControls() { return _wfExecKit().bindWorkflowExecRoutingControls.apply(null, arguments); }
    function syncWorkflowExecAutoToggle() { return _wfExecKit().syncWorkflowExecAutoToggle.apply(null, arguments); }
    function saveWorkflowExecRouting() { return _wfExecKit().saveWorkflowExecRouting.apply(null, arguments); }

    // Extracted to wf_cli_panel.js (CLI Terminal, Backend/Model Inventory, Recovery & Global Execution Panel)
    function bindWorkflowCliTabControls() { return _wfCliPanel().bindWorkflowCliTabControls.apply(null, arguments); }
    function disconnectWorkflowCliWs() { return _wfCliPanel().disconnectWorkflowCliWs.apply(null, arguments); }
    function ensureGlobalConfigExecutionRoutesShell() { return _wfCliPanel().ensureGlobalConfigExecutionRoutesShell.apply(null, arguments); }
    function openTicketInWorkflowCli() { return _wfCliPanel().openTicketInWorkflowCli.apply(null, arguments); }
    function refreshWorkflowCliTab() { return _wfCliPanel().refreshWorkflowCliTab.apply(null, arguments); }
    function refreshWorkflowCliTabIfVisible() { return _wfCliPanel().refreshWorkflowCliTabIfVisible.apply(null, arguments); }
    function refreshWorkflowConfigExecutorPills() { return _wfCliPanel().refreshWorkflowConfigExecutorPills.apply(null, arguments); }
    function refreshWorkflowGlobalExecutionPanel() { return _wfCliPanel().refreshWorkflowGlobalExecutionPanel.apply(null, arguments); }
    function renderWorkflowCliChosenModels() { return _wfCliPanel().renderWorkflowCliChosenModels.apply(null, arguments); }
    function setWorkflowCliAreaPresence() { return _wfCliPanel().setWorkflowCliAreaPresence.apply(null, arguments); }
    function syncWorkflowCliAreaPresence() { return _wfCliPanel().syncWorkflowCliAreaPresence.apply(null, arguments); }
    function syncWorkflowCliLayoutHeight() { return _wfCliPanel().syncWorkflowCliLayoutHeight.apply(null, arguments); }
    function syncWorkflowConfigTabBodies() { return _wfCliPanel().syncWorkflowConfigTabBodies.apply(null, arguments); }
    function workflowActiveDetailTab() { return _wfCliPanel().workflowActiveDetailTab.apply(null, arguments); }
    function workflowBoardProjectId() { return _wfCliPanel().workflowBoardProjectId.apply(null, arguments); }
    function workflowCliActiveBackend() { return _wfCliPanel().workflowCliActiveBackend.apply(null, arguments); }
    function workflowCliAreaContext() { return _wfCliPanel().workflowCliAreaContext.apply(null, arguments); }
    function workflowCliBackendWorkflowReady() { return _wfCliPanel().workflowCliBackendWorkflowReady.apply(null, arguments); }
    function workflowCliChosenModelKey() { return _wfCliPanel().workflowCliChosenModelKey.apply(null, arguments); }
    function workflowCliNormalizeChosenModels() { return _wfCliPanel().workflowCliNormalizeChosenModels.apply(null, arguments); }


    function openWorkflowBoardEditModal() {
        var opt = currentWorkflowBoardOption();
        if (!opt) {
            snack("Select a board first", "error");
            return;
        }
        var existing = document.getElementById("wf-board-edit-modal");
        if (existing) existing.remove();
        var color = /^#[0-9a-f]{6}$/i.test(opt.color || "") ? opt.color : "#f97316";
        var html = '' +
            '<div id="wf-board-edit-modal" role="dialog" aria-modal="true">' +
                '<div class="w-full max-w-3xl mx-4 bg-[#1a1f3a] border border-white/20 rounded-xl shadow-2xl overflow-hidden max-h-[90vh] flex flex-col">' +
                    '<div class="flex items-start justify-between gap-3 px-5 pt-5 pb-3">' +
                        '<div class="min-w-0 flex-1">' +
                            '<p class="text-[11px] uppercase tracking-wide text-gray-500 mb-1">Edit board</p>' +
                            '<h3 class="min-w-0 text-white text-lg font-semibold truncate">' + esc(opt.name) + '</h3>' +
                        '</div>' +
                        '<div class="flex flex-col items-end gap-2 flex-shrink-0">' +
                            '<button type="button" class="wf-board-edit-close text-gray-400 hover:text-white text-xl leading-none">&times;</button>' +
                            '<span class="px-1.5 py-0.5 rounded border border-white/15 bg-white/5 text-[11px] text-gray-400">' + esc(boardSourceLabel(opt.source)) + '</span>' +
                        '</div>' +
                    '</div>' +
                    '<div class="overflow-y-auto min-h-0 flex-1 p-5 space-y-3">' +
                        '<div>' +
                            '<label class="block text-xs text-gray-500 mb-1">Board name</label>' +
                            '<input type="text" id="wf-board-edit-name" class="w-full px-3 py-2 bg-[#152054] border border-white/20 rounded text-white text-sm focus:border-[#f97316] focus:outline-none" value="' + esc(opt.name) + '">' +
                        '</div>' +
                        '<div>' +
                            '<label class="block text-xs text-gray-500 mb-1">Description</label>' +
                            '<input type="text" id="wf-board-edit-desc" class="w-full px-3 py-2 bg-[#152054] border border-white/20 rounded text-white text-sm focus:border-[#f97316] focus:outline-none" value="' + esc(opt.description || "") + '" placeholder="Optional description">' +
                        '</div>' +
                        '<div>' +
                            '<label class="block text-xs text-gray-500 mb-1">Project</label>' +
                            '<select id="wf-board-edit-project" class="w-full px-3 py-2 bg-[#152054] border border-white/20 rounded text-white text-sm focus:border-[#f97316] focus:outline-none">' +
                                optionHtml(workflowLinkable.projects || [], opt.default_project_id, "name") +
                            '</select>' +
                        '</div>' +
                        '<div>' +
                            '<label class="block text-xs text-gray-500 mb-1">Board colour</label>' +
                            '<div class="flex items-center gap-3">' +
                                '<input type="color" id="wf-board-edit-color" value="' + esc(color) + '" class="w-10 h-10 rounded border border-white/20 bg-transparent cursor-pointer" style="padding:2px;">' +
                                '<span id="wf-board-edit-color-hex" class="text-xs text-gray-400 font-mono">' + esc(color) + '</span>' +
                                '<button type="button" id="wf-board-edit-color-reset" class="text-xs text-gray-500 hover:text-white underline">Reset</button>' +
                            '</div>' +
                        '</div>' +
                    '</div>' +
                    '<div class="flex items-center justify-center gap-3 px-5 py-4 border-t border-white/10 flex-shrink-0">' +
                        '<button type="button" class="wf-board-edit-close min-w-[72px] px-3 py-1.5 rounded border border-white/20 text-center text-gray-300 text-xs hover:bg-white/10">Cancel</button>' +
                        '<button type="button" id="wf-board-edit-save" class="min-w-[72px] px-3 py-1.5 rounded bg-[#f97316] text-center text-white text-xs font-medium hover:bg-[#ea580c]">Save</button>' +
                    '</div>' +
                '</div>' +
            '</div>';
        document.body.insertAdjacentHTML("beforeend", html);
        var modal = document.getElementById("wf-board-edit-modal");
        if (!modal) return;
        function closeModal() { modal.remove(); }
        modal.addEventListener("click", function (evt) { if (evt.target === modal) closeModal(); });
        modal.querySelectorAll(".wf-board-edit-close").forEach(function (btn) { btn.addEventListener("click", closeModal); });
        var colorInput = document.getElementById("wf-board-edit-color");
        var colorHex = document.getElementById("wf-board-edit-color-hex");
        if (colorInput && colorHex) {
            colorInput.addEventListener("input", function () { colorHex.textContent = colorInput.value; });
        }
        var colorReset = document.getElementById("wf-board-edit-color-reset");
        if (colorReset && colorInput && colorHex) {
            colorReset.addEventListener("click", function () {
                colorInput.value = "#f97316";
                colorHex.textContent = "#f97316";
            });
        }
        var saveBtn = document.getElementById("wf-board-edit-save");
        if (saveBtn) {
            saveBtn.addEventListener("click", function () {
                var name = (document.getElementById("wf-board-edit-name").value || "").trim() || opt.name;
                var description = (document.getElementById("wf-board-edit-desc").value || "").trim();
                var projectId = document.getElementById("wf-board-edit-project").value || null;
                var workflowEl = document.getElementById("wf-board-edit-workflow");
                var workflowId = workflowEl
                    ? (workflowEl.value || null)
                    : (opt.default_workflow_id != null ? String(opt.default_workflow_id) : null);
                var nextColor = document.getElementById("wf-board-edit-color").value || "";
                var payload = {
                    name: name,
                    description: description,
                    default_project_id: projectId ? parseInt(projectId, 10) : null,
                    default_workflow_id: workflowId ? parseInt(workflowId, 10) : null,
                    color: nextColor,
                };
                saveBtn.disabled = true;
                var boardRequest = opt.source === "database"
                    ? api("PUT", "/tickets/boards/" + encodeURIComponent(opt.id), payload)
                    : api("POST", "/tickets/external-boards/" + encodeURIComponent(opt.source) + "/" + encodeURIComponent(opt.id) + "/register", payload);
                boardRequest
                    .then(function () {
                        closeModal();
                        snack("Board saved");
                        loadWorkflowBoards();
                    })
                    .catch(function (e) {
                        saveBtn.disabled = false;
                        snack(e.message || "Failed to save board settings", "error");
                    });
            });
        }
    }

    function deleteWorkflowById(workflowId) {
        if (!workflowId) return;
        showConfirmModal({
            title: "Delete workflow",
            message: "Delete this workflow? This cannot be undone.",
            confirmLabel: "Delete",
            onConfirm: function () {
                api("DELETE", "/workflows/" + workflowId)
                    .then(function () {
                        snack("Workflow deleted");
                        if (currentWorkflowId === workflowId) {
                            currentWorkflowId = null;
                            currentWorkflow = null;
                            expandedStepId = null;
                            selectedWorkflowQueueTicketId = null;
                            workflowQueueTickets = [];
                            document.getElementById("wf-detail").classList.add("hidden");
                            document.getElementById("wf-empty").classList.remove("hidden");
                        }
                        var boardSelect = document.getElementById("wf-board-select");
                        if (boardSelect && boardSelect.value) loadWorkflowBoardTickets(boardSelect.value);
                        loadList();
                    })
                    .catch(function () { snack("Failed to delete workflow", "error"); });
            }
        });
    }

    /** Bulk delete all workflows (audit workflow kept). Shown from list row context menu only. */
    function performPurgeAll() {
        showConfirmModal({
            title: "Delete all workflows",
            message:
                "This permanently deletes every workflow in your library except the hidden audit workflow. Export anything you need first. Continue?",
            confirmLabel: "Delete all",
            onConfirm: function () {
                api("POST", "/workflows/purge-all", { confirm: true, include_audit: false })
                    .then(function (data) {
                        snack("Removed " + (data.removed != null ? data.removed : 0) + " workflow(s)");
                        currentWorkflowId = null;
                        currentWorkflow = null;
                        expandedStepId = null;
                        document.getElementById("wf-detail").classList.add("hidden");
                        document.getElementById("wf-empty").classList.remove("hidden");
                        loadList();
                    })
                    .catch(function (e) {
                        snack(e.message || "Purge failed", "error");
                    });
            }
        });
    }

    function api(method, path, body) {
        var opts = {
            method: method,
            headers: { "Content-Type": "application/json" },
            cache: method === "GET" ? "no-store" : "default"
        };
        if (body !== undefined) opts.body = JSON.stringify(body);
        return fetch(API + path, opts).then(function (r) {
            return r.text().then(function (text) {
                var data = null;
                if (text) {
                    try {
                        data = JSON.parse(text);
                    } catch (e) {
                        data = null;
                    }
                }
                if (!r.ok) {
                    var detail = data && data.detail;
                    if (typeof detail === "string" && detail.trim()) {
                        var err = new Error(detail);
                        err.workflowDetail = data;
                        throw err;
                    }
                    if (Array.isArray(detail) && detail.length) {
                        var first = detail[0] || {};
                        var loc = Array.isArray(first.loc) ? first.loc.join(".") : "";
                        var msg = first.msg || "Request failed";
                        var validationErr = new Error(loc ? (loc + ": " + msg) : msg);
                        validationErr.workflowDetail = data;
                        throw validationErr;
                    }
                    if (detail && typeof detail === "object") {
                        var objectErr = new Error(JSON.stringify(detail));
                        objectErr.workflowDetail = data;
                        throw objectErr;
                    }
                    if (data && typeof data.error === "string" && data.error.trim()) {
                        var apiErr = new Error(data.error);
                        apiErr.workflowDetail = data;
                        throw apiErr;
                    }
                    if (data && typeof data.message === "string" && data.message.trim()) {
                        var messageErr = new Error(data.message);
                        messageErr.workflowDetail = data;
                        throw messageErr;
                    }
                    var plain = (text || "").trim();
                    var genericErr = new Error(plain || ("Request failed (" + r.status + ")"));
                    genericErr.workflowDetail = data;
                    throw genericErr;
                }
                return data !== null && data !== undefined ? data : {};
            });
        });
    }

    function loadWorkflowActionsCatalog() {
        return api("GET", "/workflows/actions/catalog")
            .then(function (rows) {
                workflowActionsCatalog = Array.isArray(rows) ? rows : [];
                workflowActionsCatalogLoaded = true;
                return workflowActionsCatalog;
            })
            .catch(function () {
                workflowActionsCatalog = [];
                workflowActionsCatalogLoaded = true;
                return workflowActionsCatalog;
            });
    }

    function actionModeLabel(action) {
        if (!action) return "";
        return action.mode === "instruction" ? "Instruction" : "Recording";
    }

    function renderActionOptions(selectedId) {
        var html = '<option value="">Select saved Action...</option>';
        workflowActionsCatalog.forEach(function (action) {
            var selected = String(selectedId || "") === String(action.id) ? " selected" : "";
            var disabled = action.usable ? "" : " disabled";
            var suffix = action.usable ? actionModeLabel(action) : (action.mode === "instruction" ? "Missing instruction" : "Missing recording");
            html += '<option value="' + action.id + '"' + selected + disabled + '>' + esc(action.title) + ' - ' + esc(suffix) + '</option>';
        });
        return html;
    }

    function hydrateActionSelect(container, step) {
        var select = container.querySelector(".sf-decision-action");
        if (!select) return;
        var selected = step.action_id || (step.config && (step.config.action_id || step.config.recording_id)) || "";
        select.innerHTML = workflowActionsCatalogLoaded ? renderActionOptions(selected) : '<option value="">Loading Actions...</option>';
        if (!workflowActionsCatalogLoaded) {
            loadWorkflowActionsCatalog().then(function () {
                if (!document.body.contains(select)) return;
                select.innerHTML = renderActionOptions(selected);
                select.value = selected ? String(selected) : "";
                updateDecisionActionSummary(container);
            });
        } else {
            select.value = selected ? String(selected) : "";
        }
        updateDecisionActionSummary(container);
    }

    function updateDecisionActionSummary(container) {
        var select = container.querySelector(".sf-decision-action");
        var summary = container.querySelector(".sf-decision-action-summary");
        if (!select || !summary) return;
        var action = workflowActionsCatalog.find(function (item) { return String(item.id) === String(select.value || ""); });
        if (!action) {
            summary.textContent = "Pick one saved action from Decisions. The workflow engine will run it as a step and audit the result.";
            summary.className = "sf-decision-action-summary text-xs text-gray-500 mt-2";
            return;
        }
        summary.textContent = actionModeLabel(action) + " action" + (action.usable ? "" : " is not runnable yet") + (action.description ? " - " + action.description : "");
        summary.className = "sf-decision-action-summary text-xs mt-2 " + (action.usable ? "text-emerald-300" : "text-amber-300");
    }

    function closeWorkflowContextMenu() {
        if (wfContextMenuEl) wfContextMenuEl.classList.add("hidden");
        wfContextMenuId = null;
    }

    function ensureWorkflowContextMenu() {
        if (wfContextMenuEl) return wfContextMenuEl;
        var html = '' +
            '<div id="wf-context-menu" class="hidden fixed z-[9999] min-w-[180px] bg-[#1a1f3a] border border-white/20 rounded-lg shadow-2xl py-1">' +
                '<button type="button" data-action="configure" class="wf-cm-action w-full text-left px-3 py-2 text-sm text-gray-200 hover:bg-white/10">Configure</button>' +
                '<button type="button" data-action="duplicate" class="wf-cm-action w-full text-left px-3 py-2 text-sm text-gray-200 hover:bg-white/10">Duplicate</button>' +
                '<div class="my-1 border-t border-white/10"></div>' +
                '<button type="button" data-action="delete" class="wf-cm-action w-full text-left px-3 py-2 text-sm text-red-400 hover:bg-red-500/20">Delete</button>' +
            '</div>';
        document.body.insertAdjacentHTML("beforeend", html);
        wfContextMenuEl = document.getElementById("wf-context-menu");
        wfContextMenuEl.querySelectorAll(".wf-cm-action").forEach(function (btn) {
            btn.addEventListener("click", function (evt) {
                evt.stopPropagation();
                var action = btn.dataset.action;
                var workflowId = wfContextMenuId;
                closeWorkflowContextMenu();
                if (!workflowId) return;
                if (action === "configure") {
                    if (currentWorkflowId !== workflowId) selectWorkflow(workflowId);
                    if (typeof window.openWorkflowExecutionSetup === "function") {
                        window.openWorkflowExecutionSetup();
                    } else {
                        var setupBtn = document.getElementById("wf-sr-llm-btn");
                        if (setupBtn) setupBtn.click();
                    }
                    return;
                }
                if (action === "duplicate") {
                    api("POST", "/workflows/" + workflowId + "/duplicate")
                        .then(function (data) { snack("Workflow duplicated"); selectWorkflow(data.id); })
                        .catch(function () { snack("Failed to duplicate", "error"); });
                    return;
                }
                if (action === "delete") {
                    deleteWorkflowById(workflowId);
                }
            });
        });
        return wfContextMenuEl;
    }

    function openWorkflowContextMenu(evt, workflowId) {
        evt.preventDefault();
        evt.stopPropagation();
        var menu = ensureWorkflowContextMenu();
        wfContextMenuId = workflowId;
        menu.classList.remove("hidden");
        menu.style.left = evt.clientX + "px";
        menu.style.top = evt.clientY + "px";
        var rect = menu.getBoundingClientRect();
        if (rect.right > window.innerWidth - 8) menu.style.left = Math.max(8, window.innerWidth - rect.width - 8) + "px";
        if (rect.bottom > window.innerHeight - 8) menu.style.top = Math.max(8, window.innerHeight - rect.height - 8) + "px";
    }

    // ── Workflow list ──
    function currentWorkflowTabOrder() {
        var el = document.getElementById("wf-list");
        if (!el) return [];
        return Array.prototype.slice.call(el.querySelectorAll(".wf-workflow-tab[data-id]"))
            .map(function (tab) { return parseInt(tab.dataset.id, 10); })
            .filter(function (id) { return Number.isFinite(id); });
    }

    function persistWorkflowTabOrder() {
        var ids = currentWorkflowTabOrder();
        if (!ids.length) return;
        api("PATCH", "/workflows/order", { workflow_ids: ids })
            .then(function () { snack("Workflow order saved"); loadList(); })
            .catch(function (e) { snack(e.message || "Failed to save workflow order", "error"); loadList(); });
    }

    function bindWorkflowTabDrag(row) {
        row.draggable = true;
        row.addEventListener("dragstart", function (evt) {
            workflowTabDragId = parseInt(row.dataset.id, 10);
            row.classList.add("opacity-60", "wf-workflow-tab-dragging");
            if (evt.dataTransfer) {
                evt.dataTransfer.effectAllowed = "move";
                evt.dataTransfer.setData("text/plain", String(workflowTabDragId));
                evt.dataTransfer.setData("application/x-workflow-tab", String(workflowTabDragId));
            }
        });
        row.addEventListener("dragover", function (evt) {
            if (!workflowTabDragId || workflowTabDragId === parseInt(row.dataset.id, 10)) return;
            evt.preventDefault();
            row.classList.add("wf-workflow-tab-drop-target");
            if (evt.dataTransfer) evt.dataTransfer.dropEffect = "move";
        });
        row.addEventListener("dragleave", function () {
            row.classList.remove("wf-workflow-tab-drop-target");
        });
        row.addEventListener("drop", function (evt) {
            evt.preventDefault();
            row.classList.remove("wf-workflow-tab-drop-target");
            var list = document.getElementById("wf-list");
            var dragged = list ? list.querySelector('.wf-workflow-tab[data-id="' + workflowTabDragId + '"]') : null;
            if (!list || !dragged || dragged === row) return;
            var rect = row.getBoundingClientRect();
            var after = evt.clientX > rect.left + rect.width / 2;
            list.insertBefore(dragged, after ? row.nextSibling : row);
            persistWorkflowTabOrder();
        });
        row.addEventListener("dragend", function () {
            row.classList.remove("opacity-60", "wf-workflow-tab-dragging");
            var list = document.getElementById("wf-list");
            if (list) {
                list.querySelectorAll(".wf-workflow-tab").forEach(function (tab) {
                    tab.classList.remove("wf-workflow-tab-drop-target");
                });
            }
            workflowTabDragId = null;
        });
    }

    function loadList() {
        return api("GET", "/workflows?limit=50")
            .then(function (data) {
                var el = document.getElementById("wf-list");
                if (!data.length) {
                    el.innerHTML = "";
                    return;
                }
                el.innerHTML = data.map(function (w) {
                    var isActive = currentWorkflowId === w.id;
                    var title = w.name + (isActive ? " (double-click to rename)" : "");
                    return '<button type="button" class="wf-workflow-tab px-4 py-2 text-sm text-gray-400' + (isActive ? " active" : "") + '" data-id="' + w.id + '" role="tab" aria-selected="' + (isActive ? "true" : "false") + '" tabindex="' + (isActive ? "0" : "-1") + '" title="' + esc(title) + '">' + workflowTabTitleHtml(w.name) + "</button>";
                }).join("");
                el.querySelectorAll("[data-id]").forEach(function (row) {
                    bindWorkflowTabDrag(row);
                    row.addEventListener("click", function () { selectWorkflow(parseInt(row.dataset.id, 10)); });
                    row.addEventListener("dblclick", function (evt) {
                        evt.preventDefault();
                        evt.stopPropagation();
                        if (currentWorkflowId === parseInt(row.dataset.id, 10)) beginWorkflowTabRename(row);
                    });
                    row.addEventListener("contextmenu", function (evt) {
                        openWorkflowContextMenu(evt, parseInt(row.dataset.id, 10));
                    });
                });
                var activeTab = currentWorkflowId != null ? el.querySelector('[data-id="' + currentWorkflowId + '"]') : null;
                if (activeTab && typeof activeTab.scrollIntoView === "function") {
                    activeTab.scrollIntoView({ block: "nearest", inline: "nearest" });
                }
                scheduleWorkflowTabMarquees();

                if (data.length && !currentWorkflow) {
                    var pickId = currentWorkflowId;
                    if (!pickId || !data.some(function (w) { return w.id === pickId; })) {
                        var lastId = null;
                        try { lastId = parseInt(localStorage.getItem("wf_last_selected"), 10); } catch (e) {}
                        pickId = (lastId && data.some(function (w) { return w.id === lastId; })) ? lastId : data[0].id;
                    }
                    if (currentWorkflowId !== pickId) {
                        selectWorkflow(pickId);
                    } else {
                        loadDetail(pickId);
                    }
                }
            }).catch(function (e) {
                console.error("Load workflows failed", e);
            });
    }

    function readPersistedWorkflowDetailTab() {
        try {
            var tab = localStorage.getItem("wf_detail_tab_v2") || "loop";
            if (tab === "activity") tab = "loop";
            return ["loop", "tickets", "cli", "runs"].indexOf(tab) >= 0 ? tab : "loop";
        } catch (e) {
            return "loop";
        }
    }

    function persistWorkflowDetailTab(tab) {
        if (!tab) return;
        try { localStorage.setItem("wf_detail_tab_v2", tab); } catch (e) {}
    }

    function restoreWorkflowDetailTab() {
        var tab = readPersistedWorkflowDetailTab();
        if (tab === "runs") {
            var runsTabBtn = document.getElementById("wf-runs-tab-btn");
            if (!runsTabBtn || runsTabBtn.classList.contains("hidden")) tab = "loop";
        }
        switchTab(tab, { persist: false });
    }

    function selectWorkflow(id) {
        currentWorkflowId = id;
        expandedStepId = null;
        selectedWorkflowQueueTicketId = null;
        workflowRunsFilterTicketId = null;
        loopFeedRunId = null;
        workflowBoardSelectionExplicit = false;
        try { localStorage.setItem("wf_last_selected", id); } catch (e) {}
        loadList();
        loadDetail(id);
        var boardSelect = document.getElementById("wf-board-select");
        if (boardSelect && boardSelect.value) loadWorkflowBoardTickets(boardSelect.value);
    }

    function getActiveWorkflowTab() {
        if (currentWorkflowId == null) return null;
        var list = document.getElementById("wf-list");
        return list ? list.querySelector('.wf-workflow-tab[data-id="' + currentWorkflowId + '"]') : null;
    }

    function hasWorkflowQueueTarget() {
        var detail = document.getElementById("wf-detail");
        if (!currentWorkflowId || !currentWorkflow || !detail || detail.classList.contains("hidden")) return false;
        var tab = getActiveWorkflowTab();
        return !!(tab && tab.classList.contains("active") && tab.getAttribute("aria-selected") === "true");
    }

    function getWorkflowRenameDraftName() {
        var tab = getActiveWorkflowTab();
        var input = tab ? tab.querySelector(".wf-workflow-tab-rename") : null;
        if (input) return (input.value || "").trim();
        return currentWorkflow && currentWorkflow.name ? String(currentWorkflow.name).trim() : "";
    }

    function finishWorkflowTabRename(nextName) {
        var tab = getActiveWorkflowTab();
        if (!tab) return;
        var name = nextName || "Untitled Workflow";
        tab.innerHTML = workflowTabTitleHtml(name);
        tab.title = name + " (double-click to rename)";
        scheduleWorkflowTabMarquees();
    }

    function cancelWorkflowTabRename() {
        finishWorkflowTabRename(currentWorkflow && currentWorkflow.name ? currentWorkflow.name : "Untitled Workflow");
    }

    function beginWorkflowTabRename(tab) {
        if (!tab || tab.querySelector(".wf-workflow-tab-rename")) return;
        var titleEl = tab.querySelector(".wf-workflow-tab-title");
        var currentName = currentWorkflow && currentWorkflow.name ? currentWorkflow.name : "";
        if (!currentName) currentName = titleEl ? titleEl.textContent.trim() : (tab.textContent || "").trim();
        var input = document.createElement("input");
        input.type = "text";
        input.className = "wf-workflow-tab-rename";
        input.value = currentName;
        input.setAttribute("aria-label", "Workflow name");
        tab.textContent = "";
        tab.appendChild(input);
        input.focus();
        input.select();
        input.addEventListener("click", function (evt) { evt.stopPropagation(); });
        input.addEventListener("keydown", function (evt) {
            if (evt.key === "Enter") {
                evt.preventDefault();
                saveWorkflowName();
            }
            if (evt.key === "Escape") {
                evt.preventDefault();
                cancelWorkflowTabRename();
            }
        });
    }

    function saveWorkflowName() {
        if (!currentWorkflowId) return;
        if (document.getElementById("wf-loop-step-modal") && !document.getElementById("wf-loop-step-modal").classList.contains("hidden")) {
            return;
        }
        var statusEl = document.getElementById("wf-name-save-status");
        var nextName = getWorkflowRenameDraftName() || "Untitled Workflow";
        var currentName = currentWorkflow && currentWorkflow.name ? String(currentWorkflow.name).trim() : "";
        if (nextName === currentName) {
            finishWorkflowTabRename(nextName);
            return;
        }
        if (statusEl) statusEl.textContent = "Saving...";
        api("PATCH", "/workflows/" + currentWorkflowId, { name: nextName })
            .then(function () {
                if (currentWorkflow) currentWorkflow.name = nextName;
                finishWorkflowTabRename(nextName);
                if (statusEl) {
                    statusEl.textContent = "Saved";
                    setTimeout(function () { if (statusEl) statusEl.textContent = ""; }, 1500);
                }
                loadList();
            })
            .catch(function (e) {
                if (statusEl) statusEl.textContent = "Failed";
                snack(e.message || "Failed to save workflow name", "error");
            });
    }

    function finishDetailTabRestore() {
        if (!shouldRestoreDetailTabOnce) return;
        shouldRestoreDetailTabOnce = false;
        restoreWorkflowDetailTab();
    }

    function workflowDetailTargetTab(restoreTabAfterLoad) {
        var tab = restoreTabAfterLoad ? readPersistedWorkflowDetailTab() : workflowActiveDetailTab();
        if (tab === "activity") tab = "tickets";
        if (["tickets", "loop", "cli", "runs"].indexOf(tab) < 0) tab = "tickets";
        return tab;
    }

    function loadDetail(id) {
        var restoreTabAfterLoad = shouldRestoreDetailTabOnce;
        api("GET", "/workflows/" + id).then(function (data) {
            var targetTab = workflowDetailTargetTab(restoreTabAfterLoad);
            var eagerRunsData = targetTab === "runs";
            var eagerCliData = targetTab === "cli";
            currentWorkflow = data;
            document.getElementById("wf-empty").classList.add("hidden");
            document.getElementById("wf-detail").classList.remove("hidden");
            renderSteps(data.steps || []);
            renderRuns(data.runs || []);
            renderRunSettings(data);
            loadWorkflowTicketQueue();
            var activeRunsPromise = eagerRunsData ? loadActiveRuns() : Promise.resolve();
            if (eagerRunsData || eagerCliData) loadWorkflowExecutionSessions({ quiet: !eagerRunsData });
            if (eagerRunsData) {
                loadWorkflowRunHistory({ quiet: true });
                loadOrchestratorTimeline({ quiet: true });
                checkActiveRun();
            } else {
                requestAnimationFrame(function () {
                    loadActiveRuns();
                    checkActiveRun();
                });
            }
            syncWorkflowRunsTabVisibility();
            scheduleWorkflowTabMarquees();
            syncWorkflowHarnessHandoffButton();
            workflowWorkspaceMemoryLoadedFor = null;
            if (targetTab === "loop" || targetTab === "cli") {
                requestAnimationFrame(loadWorkflowWorkspaceMemory);
            }
            syncWorkflowCliAreaPresence({ reason: "load-detail", eager: eagerCliData });
            if (restoreTabAfterLoad) {
                if (activeRunsPromise && typeof activeRunsPromise.then === "function") {
                    activeRunsPromise.finally(finishDetailTabRestore);
                } else {
                    finishDetailTabRestore();
                }
            }
        }).catch(function () { snack("Failed to load workflow", "error"); });
    }

    function loadWorkflowWorkspaceMemory() {
        if (!currentWorkflowId || String(workflowWorkspaceMemoryLoadedFor) === String(currentWorkflowId)) {
            return Promise.resolve();
        }
        var requestedId = currentWorkflowId;
        return api("GET", "/workflows/" + requestedId + "/workspace-memory").then(function (mem) {
            if (String(currentWorkflowId) !== String(requestedId)) return;
            workflowWorkspaceMemoryLoadedFor = requestedId;
            var el = document.getElementById("wf-config-agent-map");
            if (!el) return;
            var paths = (mem && mem.workspace && mem.workspace.companion_paths) || {};
            el.value = paths.workflow ? (paths.workflow + "/agents.md") : "";
        }).catch(function () {});
    }

    function normalizeWorkflowBoardOption(source, board) {
        if (!board || board.id == null) return null;
        source = source || board.source || "database";
        return {
            id: String(board.id),
            source: source,
            name: board.name || "Untitled Board",
            project_name: board.project_name || "",
            project_key: board.project_key || "",
            url: board.url || board.external_url || "",
            local_id: board.local_id || (source === "database" ? board.id : null),
            default_project_id: board.default_project_id || null,
            default_workflow_id: board.default_workflow_id || null,
            description: board.description || "",
            color: board.color || "",
            whatsapp_links: Array.isArray(board.whatsapp_links) ? board.whatsapp_links : [],
            value: source + ":" + String(board.id),
            label: (board.name || "Untitled Board") + " [" + boardSourceLabel(source) + "]"
        };
    }

    function renderWorkflowBoardSelect(options, preferredValue, renderOptions) {
        var select = document.getElementById("wf-board-select");
        if (!select) return;
        renderOptions = renderOptions || {};
        workflowBoardOptions = options || [];
        if (!workflowBoardOptions.length) {
            select.innerHTML = '<option value="">No boards available</option>';
            renderWorkflowBoardTickets(null, null, "No boards available.");
            return;
        }
        var groups = [
            { source: "database", label: "Local" },
            { source: "trello", label: "Trello" },
            { source: "jira", label: "Jira" }
        ];
        var html = "";
        groups.forEach(function (group) {
            var items = workflowBoardOptions.filter(function (opt) { return opt.source === group.source; });
            if (!items.length) return;
            html += '<optgroup label="' + esc(group.label) + '">';
            html += items.map(function (opt) {
                var projectName = projectNameById(opt.default_project_id);
                if (!projectName && opt.project_name && String(opt.project_name).toLowerCase() !== String(opt.name || "").toLowerCase()) {
                    projectName = opt.project_name + (opt.project_key ? " (" + opt.project_key + ")" : "");
                }
                var label = opt.name + (projectName ? "  [" + projectName + "]" : "");
                return '<option value="' + esc(opt.value) + '">' + esc(label) + '</option>';
            }).join("");
            html += '</optgroup>';
        });
        var currentValue = select.value || "";
        select.innerHTML = html;
        var saved = "";
        try { saved = localStorage.getItem("wf_board_selected") || ""; } catch (e) {}
        var selected = "";
        if (preferredValue && workflowBoardOptions.some(function (opt) { return opt.value === preferredValue; })) {
            selected = preferredValue;
        } else if (currentValue && workflowBoardOptions.some(function (opt) { return opt.value === currentValue; })) {
            selected = currentValue;
        } else if (workflowBoardOptions.some(function (opt) { return opt.value === saved; })) {
            selected = saved;
        } else {
            selected = workflowBoardOptions[0].value;
        }
        select.value = selected;
        if (
            renderOptions.skipReloadIfUnchanged &&
            currentValue &&
            currentValue === selected &&
            workflowBoardRenderState &&
            workflowBoardRenderState.selected &&
            workflowBoardRenderState.selected.value === selected
        ) {
            return;
        }
        loadWorkflowBoardTickets(selected);
    }

    function buildWorkflowBoardOptions(localBoards, external) {
        var options = [];
        var seen = {};
        localBoards = Array.isArray(localBoards) ? localBoards : [];
        external = external || {};

        workflowDatabaseBoards = localBoards.filter(function (b) { return (b.source || "database") === "database"; });
        workflowDatabaseBoards.forEach(function (b) {
            var opt = normalizeWorkflowBoardOption("database", b);
            if (opt) { options.push(opt); seen[opt.value] = true; }
        });
        (external.trello || []).forEach(function (b) {
            var opt = normalizeWorkflowBoardOption("trello", b);
            if (opt && !seen[opt.value]) { options.push(opt); seen[opt.value] = true; }
        });
        (external.jira || []).forEach(function (b) {
            var opt = normalizeWorkflowBoardOption("jira", b);
            if (opt && !seen[opt.value]) { options.push(opt); seen[opt.value] = true; }
        });
        localBoards.filter(function (b) {
            var source = (b.source || "").toLowerCase();
            return source === "trello" || source === "jira";
        }).forEach(function (b) {
            var opt = normalizeWorkflowBoardOption(b.source, {
                id: b.external_board_id || b.id,
                name: b.name,
                url: b.external_url,
                local_id: b.id,
                default_project_id: b.default_project_id,
                default_workflow_id: b.default_workflow_id,
                color: b.color,
                whatsapp_links: b.whatsapp_links || []
            });
            if (opt && !seen[opt.value]) { options.push(opt); seen[opt.value] = true; }
        });
        return options;
    }

    function renderWorkflowBoardSpinner(label) {
        var list = document.getElementById("wf-board-ticket-list");
        if (!list) return;
        var text = label ? '<span class="mt-3 text-xs text-gray-500">' + esc(label) + '</span>' : "";
        list.innerHTML = '' +
            '<div class="h-full min-h-[180px] flex flex-col items-center justify-center">' +
                '<span class="inline-block w-6 h-6 rounded-full border-2 border-white/15 border-t-[#f97316]" style="animation: wf-spin 0.75s linear infinite;"></span>' +
                text +
            '</div>';
    }

    function workflowBoardLocalId(selected) {
        if (!selected) return "";
        return selected.source === "database" ? selected.id : (selected.local_id || "");
    }

    function attachWorkflowBoardWhatsappLinks(data, selected) {
        var localBoardId = workflowBoardLocalId(selected);
        if (!localBoardId) return Promise.resolve(data || {});
        return api("GET", "/tickets/boards/" + encodeURIComponent(localBoardId) + "/whatsapp-links")
            .then(function (links) {
                var merged = data || {};
                merged.whatsapp_links = Array.isArray(links) ? links : [];
                return merged;
            })
            .catch(function () { return data || {}; });
    }

    function refreshWorkflowExternalBoards(localBoards, preferredValue, attempt) {
        attempt = attempt || 0;
        return api("GET", "/tickets/external-boards").catch(function () {
            return { trello: [], jira: [], cache_ready: true, cache_stale: false };
        }).then(function (external) {
            external = external || {};
            renderWorkflowBoardSelect(buildWorkflowBoardOptions(localBoards, external), preferredValue, {
                skipReloadIfUnchanged: true
            });
            if (external.cache_ready === false && attempt < 30) {
                setTimeout(function () {
                    refreshWorkflowExternalBoards(localBoards, preferredValue, attempt + 1);
                }, 500);
            }
            return external;
        });
    }

    // Extracted to wf_whatsapp_modal.js (WhatsApp Snapshot Ticket Preview & Compose Modal)
    function closeWorkflowWhatsappMediaPreview() { return _wfWhatsappModal().closeWorkflowWhatsappMediaPreview.apply(null, arguments); }
    function closeWorkflowWhatsappTicketModal() { return _wfWhatsappModal().closeWorkflowWhatsappTicketModal.apply(null, arguments); }
    function loadWorkflowWhatsappTicketPreview() { return _wfWhatsappModal().loadWorkflowWhatsappTicketPreview.apply(null, arguments); }
    function submitWorkflowWhatsappTicketModal() { return _wfWhatsappModal().submitWorkflowWhatsappTicketModal.apply(null, arguments); }


    function loadWorkflowBoards() {
        var select = document.getElementById("wf-board-select");
        var preferredValue = "";
        if (select) {
            preferredValue = select.value || "";
            if (!preferredValue) {
                try { preferredValue = localStorage.getItem("wf_board_selected") || ""; } catch (e) {}
            }
            select.innerHTML = '<option value="">Loading boards...</option>';
        }

        api("GET", "/tickets/boards").then(function (localBoards) {
            localBoards = Array.isArray(localBoards) ? localBoards : [];
            renderWorkflowBoardSelect(buildWorkflowBoardOptions(localBoards, null), preferredValue);
            refreshWorkflowExternalBoards(localBoards, preferredValue);
        }).catch(function () {
            if (select) select.innerHTML = '<option value="">Failed to load boards</option>';
            renderWorkflowBoardTickets(null, null, "Failed to load boards.");
        });

        api("GET", "/tickets/linkable").then(function (data) {
            workflowLinkable = data || { projects: [], workflows: [] };
        }).catch(function () {
            workflowLinkable = { projects: [], workflows: [] };
        });
    }

    function loadWorkflowBoardTickets(value, attempt) {
        var selected = workflowBoardOptions.filter(function (opt) { return opt.value === value; })[0];
        var list = document.getElementById("wf-board-ticket-list");
        if (!selected || !list) return;
        attempt = attempt || 0;
        if (attempt === 0) {
            workflowBoardLoadToken += 1;
            try { localStorage.setItem("wf_board_selected", value); } catch (e) {}
            renderWorkflowBoardSpinner("Loading tickets...");
        }
        var token = workflowBoardLoadToken;

        var path = selected.source === "database"
            ? "/tickets/boards/" + encodeURIComponent(selected.id) + "/workflow-view"
            : "/tickets/external-boards/" + encodeURIComponent(selected.source) + "/" + encodeURIComponent(selected.id);

        api("GET", path).then(function (data) {
            if (token !== workflowBoardLoadToken) return;
            var hasLaneData = !!(data && Array.isArray(data.lanes) && data.lanes.length);
            if (selected.source !== "database" && data && data.cache_ready === false && !hasLaneData && attempt < 60) {
                renderWorkflowBoardSpinner("Syncing board tickets...");
                setTimeout(function () {
                    if (token !== workflowBoardLoadToken) return;
                    loadWorkflowBoardTickets(value, attempt + 1);
                }, 800);
                return;
            }
            attachWorkflowBoardWhatsappLinks(data, selected).then(function (merged) {
                if (token !== workflowBoardLoadToken) return;
                renderWorkflowBoardTickets(merged, selected, "");
            });
        }).catch(function (e) {
            if (token !== workflowBoardLoadToken) return;
            renderWorkflowBoardTickets(null, selected, e.message || "Failed to load tickets.");
        });
    }

    function workflowBoardExecutionOrderCompare(a, b) {
        var rawQueueA = a && a.workflow_queue_position;
        var rawQueueB = b && b.workflow_queue_position;
        var queueA = rawQueueA !== null && rawQueueA !== undefined && Number.isFinite(Number(rawQueueA)) ? Number(rawQueueA) : null;
        var queueB = rawQueueB !== null && rawQueueB !== undefined && Number.isFinite(Number(rawQueueB)) ? Number(rawQueueB) : null;
        if (queueA !== null && queueB !== null && queueA !== queueB) return queueA - queueB;
        var posA = Number.isFinite(Number(a && a.position)) ? Number(a.position) : 0;
        var posB = Number.isFinite(Number(b && b.position)) ? Number(b.position) : 0;
        if (posA !== posB) return posA - posB;
        return Number(a && a.id || 0) - Number(b && b.id || 0);
    }

    function renderWorkflowBoardTickets(board, selected, message) {
        var list = document.getElementById("wf-board-ticket-list");
        if (!list) return;
        if (message && !board) {
            list.innerHTML = '<p class="text-sm text-gray-500">' + esc(message) + '</p>';
            workflowBoardRenderState = { data: null, selected: null };
            return;
        }
        var lanes = board && Array.isArray(board.lanes) ? board.lanes : [];
        if (!lanes.length) {
            list.innerHTML = '<p class="text-sm text-gray-500">' + esc(message || "No columns or tickets found for this board.") + '</p>';
            workflowBoardRenderState = { data: null, selected: selected || null };
            return;
        }

        workflowBoardRenderState = { data: board, selected: selected };
        workflowBoardTicketByKey = {};
        var ticketUi = ensureWorkflowTicketUi();
        var isLocal = !!(selected && selected.source === "database");
        var boardHasProject = !!(selected && selected.default_project_id);
        var boardData = board || {};
        var expandedLaneId = getWorkflowListExpandedLaneId(lanes, selected);

        list.innerHTML = "";
        list.classList.toggle("wf-board-ticket-list--blocked", !boardHasProject);
        if (message) {
            var msgEl = document.createElement("div");
            msgEl.className = "text-xs text-amber-300 mb-2";
            msgEl.textContent = message;
            list.appendChild(msgEl);
        }
        if (!boardHasProject) {
            var warnEl = document.createElement("div");
            warnEl.className = "mb-2 rounded border border-amber-500/30 bg-amber-500/10 px-2 py-1.5 text-xs text-amber-200";
            warnEl.textContent = "This board is not linked to a project, so tickets cannot be added to a workflow. Click the gear icon next to the board dropdown to link it to a project.";
            list.appendChild(warnEl);
        }

        lanes.forEach(function (lane) {
            var tickets = Array.isArray(lane.tickets) ? lane.tickets : [];
            // Mission Control is an execution surface. Preserve the board's
            // explicit lane order here so the list agrees with the workflow
            // queue and auto-advance order. The ticket-board page can still
            // use its complexity-first triage sort.
            tickets = tickets.slice().sort(workflowBoardExecutionOrderCompare);
            var laneId = lane.id != null ? String(lane.id) : "";
            var isExpanded = expandedLaneId && laneId === String(expandedLaneId);
            var section = document.createElement("section");
            section.className = "kb-ticket-list-section" + (isExpanded ? " kb-ticket-list-section--expanded" : "");
            section.dataset.laneId = laneId;
            // Render the compact queue controls up front. Workflow loading and
            // board loading race on first paint; availability is synchronized
            // below once the selected workflow is known.
            var showAddAll = boardHasProject;
            var addAllHtml = showAddAll
                ? '<button type="button" class="wf-lane-add-all-board-tickets" data-lane-id="' + esc(laneId) + '" title="Add all tickets in this column to the workflow queue">Add all</button>'
                : "";
            section.innerHTML =
                '<div class="kb-ticket-list-section-head-row">' +
                    '<button type="button" class="kb-ticket-list-section-head flex-1 min-w-0" aria-expanded="' + (isExpanded ? "true" : "false") + '">' +
                        workflowListLaneChevronSvg() +
                        '<span class="kb-ticket-list-section-title">' + esc(lane.name || "Column") + "</span>" +
                        '<span class="kb-ticket-list-section-count">' + tickets.length + "</span>" +
                    "</button>" +
                    addAllHtml +
                "</div>";
            var body = document.createElement("div");
            body.className = "kb-ticket-list-section-body space-y-1";
            body.hidden = !isExpanded;
            if (!tickets.length) {
                body.innerHTML = '<div class="px-3 py-2 text-xs text-gray-500 italic border border-dashed border-white/10 rounded">No tickets</div>';
            } else if (ticketUi) {
                tickets.forEach(function (ticket) {
                    var row = ticketUi.createTicketListRow(ticket, isLocal, boardData, {
                        hideWorkflow: true,
                        hideTransfer: true,
                        hideCopy: true,
                        hideAgent: true,
                        disableListDrag: true,
                        showAddToWorkflow: boardHasProject,
                    });
                    bindWorkflowBoardListRow(row, ticket, lane, selected, board);
                    body.appendChild(row);
                });
            } else {
                body.innerHTML = '<div class="px-3 py-2 text-xs text-gray-500">Ticket list unavailable.</div>';
            }
            section.appendChild(body);
            list.appendChild(section);
        });

        bindWorkflowListLaneAccordion(list, lanes, selected);
        list.querySelectorAll(".wf-lane-add-all-board-tickets").forEach(function (btn) {
            var laneId = btn.dataset.laneId || "";
            btn.disabled = getAddableBoardTicketItems(laneId).length === 0;
        });
        refreshWorkflowBoardTicketDragBindings(list);
        initWorkflowListRowMarquees(list);
        refreshWorkflowBoardTicketsFromQueue();
    }

    function getSelectedBoardLocalId() {
        var select = document.getElementById("wf-board-select");
        if (!select || !select.value) return "";
        var selected = workflowBoardOptions.filter(function (opt) { return opt.value === select.value; })[0];
        return workflowBoardLocalId(selected);
    }

    // Soft refresh — only update step statuses/results without rebuilding DOM
    function softRefresh() {
        if (!currentWorkflowId) return Promise.resolve();
        return api("GET", "/workflows/" + currentWorkflowId).then(function (data) {
            currentWorkflow = data;
            var steps = data.steps || [];
            var preserveOpenEditor = isStepEditorInteractionActive();
            if (!preserveOpenEditor) {
                renderSteps(steps);
            }
            renderRuns(data.runs || []);
            // Update live card state so buttons/highlights follow active step.
            steps.forEach(function (s) {
                applyLiveStepCardState(s, steps);
                var card = document.querySelector('.step-card[data-step-id="' + s.id + '"]');
                if (!card) return;
                // Refresh history tab if it's currently visible
            });
            // loadActiveRuns owns the command-center, timeline, memory and
            // activity-feed refresh. Calling those again here doubled every
            // request during live execution and made event bursts freeze the UI.
            return loadActiveRuns();
        }).catch(function () {});
    }

    function scheduleWorkflowLiveRefresh() {
        workflowWsRefreshQueued = true;
        if (workflowWsRefreshTimer || workflowWsRefreshInFlight) return;
        workflowWsRefreshTimer = setTimeout(function flushWorkflowLiveRefresh() {
            workflowWsRefreshTimer = null;
            workflowWsRefreshQueued = false;
            workflowWsRefreshInFlight = true;

            var requests = [];
            if (currentWorkflowId) requests.push(softRefresh());
            else requests.push(loadList());

            // Workflow names/order change rarely. Keep the tabs fresh without
            // rebuilding them for every model token, tool call and heartbeat.
            if (Date.now() - workflowWsListRefreshedAt >= 5000) {
                workflowWsListRefreshedAt = Date.now();
                if (currentWorkflowId) requests.push(loadList());
            }

            Promise.allSettled(requests).finally(function () {
                workflowWsRefreshInFlight = false;
                if (workflowWsRefreshQueued) scheduleWorkflowLiveRefresh();
            });
        }, 250);
    }

    function formatElapsed(seconds) {
        var total = Math.max(0, parseInt(seconds, 10) || 0);
        var h = Math.floor(total / 3600);
        var m = Math.floor((total % 3600) / 60);
        var s = total % 60;
        return String(h).padStart(2, "0") + ":" + String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
    }

    function parseJiraDurationToSeconds(text) {
        if (!text) return 0;
        var raw = String(text).trim().toLowerCase();
        if (!raw || raw === "-") return 0;
        var total = 0;
        var re = /(\d+)\s*([wdhms])/g;
        var match;
        while ((match = re.exec(raw))) {
            var n = parseInt(match[1], 10) || 0;
            if (match[2] === "w") total += n * 5 * 8 * 3600;
            else if (match[2] === "d") total += n * 8 * 3600;
            else if (match[2] === "h") total += n * 3600;
            else if (match[2] === "m") total += n * 60;
            else if (match[2] === "s") total += n;
        }
        return total;
    }

    function workflowQueueTicketBaseSeconds(ticket) {
        return parseJiraDurationToSeconds(ticket && ticket.time_spent);
    }

    function workflowQueueTicketRunSeconds(ticket) {
        if (!ticket || !ticket.id) return 0;
        var run = activeRunByTicketId(ticket.id);
        if (run) {
            var status = String(run.status || "").toLowerCase();
            if (status === "running" || status === "waiting") {
                delete workflowTicketPendingRunStartedAt[String(ticket.id)];
                return workflowRunDurationSeconds(run);
            }
        }
        var pendingStarted = workflowTicketPendingRunStartedAt[String(ticket.id)];
        if (pendingStarted) {
            return Math.max(0, Math.floor((Date.now() - pendingStarted) / 1000));
        }
        return 0;
    }

    function workflowQueueTicketDisplaySeconds(ticket) {
        return workflowQueueTicketBaseSeconds(ticket) + workflowQueueTicketRunSeconds(ticket);
    }

    function workflowQueueTicketTimeLabel(ticket) {
        return formatElapsed(workflowQueueTicketDisplaySeconds(ticket));
    }

    function workflowQueueTicketTimeIsLive(ticket) {
        if (!ticket || !ticket.id) return false;
        if (workflowTicketPendingRunStartedAt[String(ticket.id)]) return true;
        var run = activeRunByTicketId(ticket.id);
        if (!run) return false;
        var status = String(run.status || "").toLowerCase();
        return status === "running" || status === "waiting";
    }

    function tickWorkflowTicketTimers() {
        var hasLive = false;
        document.querySelectorAll(".wf-ticket-time-display").forEach(function (el) {
            var ticketId = el.dataset.ticketId;
            var ticket = workflowQueueTicketById(ticketId);
            if (!ticket) return;
            el.textContent = formatElapsed(workflowQueueTicketDisplaySeconds(ticket));
            if (workflowQueueTicketTimeIsLive(ticket)) hasLive = true;
        });
        renderWorkflowBoardTimeTotal();
        if (!hasLive && workflowTicketTimerInterval) {
            clearInterval(workflowTicketTimerInterval);
            workflowTicketTimerInterval = null;
        }
    }

    function ensureWorkflowTicketTimerTick() {
        tickWorkflowTicketTimers();
        if (workflowTicketTimerInterval) return;
        var needsTimer = (workflowQueueTickets || []).some(function (ticket) {
            return workflowQueueTicketTimeIsLive(ticket);
        });
        if (!needsTimer) return;
        workflowTicketTimerInterval = setInterval(tickWorkflowTicketTimers, 1000);
    }

    function workflowRunDurationSeconds(run) {
        if (!run) return 0;
        var status = String(run.status || "").toLowerCase();
        if ((status === "running" || status === "waiting") && run.elapsed_seconds != null) {
            return Math.max(0, parseInt(run.elapsed_seconds, 10) || 0);
        }
        if (run.started_at && run.completed_at) {
            var started = Date.parse(run.started_at);
            var ended = Date.parse(run.completed_at);
            if (!isNaN(started) && !isNaN(ended) && ended > started) {
                return Math.floor((ended - started) / 1000);
            }
        }
        if (run.started_at && (status === "running" || status === "waiting")) {
            var startMs = Date.parse(run.started_at);
            if (!isNaN(startMs)) return Math.max(0, Math.floor((Date.now() - startMs) / 1000));
        }
        return 0;
    }

    function updateWorkflowTabRunControls(activeRuns) {
        var run = currentWorkflowActiveRun(activeRuns);
        var timerEl = document.getElementById("wf-tab-run-timer");
        var stopBtn = document.getElementById("wf-tab-run-stop");
        if (!timerEl || !stopBtn) return;
        if (!run) {
            timerEl.classList.add("hidden");
            stopBtn.classList.add("hidden");
            timerEl.textContent = "";
            if (workflowTabRunTimerInterval) {
                clearInterval(workflowTabRunTimerInterval);
                workflowTabRunTimerInterval = null;
            }
            return;
        }
        timerEl.classList.remove("hidden");
        stopBtn.classList.remove("hidden");
        stopBtn.dataset.workflowId = String(run.workflow_id);
        stopBtn.dataset.runId = String(run.id);
        timerEl.textContent = workflowRunStatusLabel(run.status) + " · " + formatElapsed(workflowRunDurationSeconds(run));
        if (!workflowTabRunTimerInterval) {
            workflowTabRunTimerInterval = setInterval(function () {
                var active = currentWorkflowActiveRun();
                if (!active) {
                    updateWorkflowTabRunControls([]);
                    return;
                }
                var el = document.getElementById("wf-tab-run-timer");
                if (el) el.textContent = workflowRunStatusLabel(active.status) + " · " + formatElapsed(workflowRunDurationSeconds(active));
            }, 1000);
        }
    }

    function workflowRunStatusLabel(status) {
        var labels = {
            queued: "Queued",
            preflight: "Preflight",
            running: "Running",
            waiting: "Waiting for you",
            retrying: "Retrying",
            completed: "Completed",
            passed: "Passed",
            failed: "Failed",
            cancelled: "Cancelled",
            skipped: "Skipped"
        };
        var key = String(status || "running").toLowerCase();
        return labels[key] || key.replace(/_/g, " ").replace(/^./, function (c) { return c.toUpperCase(); });
    }

    function cancelWorkflowRun(workflowId, runId, buttonEl) {
        if (!workflowId || !runId) return Promise.resolve();
        if (buttonEl) buttonEl.disabled = true;
        return api("POST", "/workflows/" + encodeURIComponent(workflowId) + "/cancel-run/" + encodeURIComponent(runId))
            .then(function (resp) {
                snack(workflowFeedbackText(resp, "Run cancelled"));
                stopPolling();
                loadActiveRuns();
                if (currentWorkflowId) loadDetail(currentWorkflowId);
            })
            .catch(function (e) {
                if (buttonEl) buttonEl.disabled = false;
                snack(workflowErrorText(e, "Failed to cancel"), "error");
            });
    }

    function workflowRunMatchesSelectedBoard(run) {
        if (!run) return false;
        var selected = getSelectedWorkflowBoardOption();
        if (!selected) return true;
        var localBoardId = workflowBoardLocalId(selected);
        if (localBoardId && run.board_id != null && String(run.board_id) === String(localBoardId)) return true;
        if (selected.name && run.board_name && String(run.board_name).toLowerCase() === String(selected.name).toLowerCase()) return true;
        if (run.ticket_id) {
            var ticket = workflowQueueTicketById(run.ticket_id);
            if (ticket && workflowTicketMatchesSelectedBoard(ticket, selected)) return true;
        }
        return false;
    }

    function boardWorkflowRunTotalSeconds() {
        var runs = (latestActiveRuns || []).concat(latestWorkflowRunHistoryAll || []);
        var seen = {};
        var total = 0;
        runs.forEach(function (run) {
            if (!run || !run.id || seen[String(run.id)]) return;
            if (currentWorkflowId && String(run.workflow_id) !== String(currentWorkflowId)) return;
            if (!workflowRunMatchesSelectedBoard(run)) return;
            seen[String(run.id)] = true;
            total += workflowRunDurationSeconds(run);
        });
        return total;
    }

    function renderWorkflowBoardTimeTotal() {
        var el = document.getElementById("wf-workflow-board-time-total");
        if (!el) return;
        var visible = workflowQueueTicketsForSelectedBoard(workflowQueueTickets || []);
        if (!visible.length) {
            el.classList.add("hidden");
            el.textContent = "";
            return;
        }
        var total = visible.reduce(function (sum, ticket) {
            return sum + workflowQueueTicketDisplaySeconds(ticket);
        }, 0);
        el.classList.remove("hidden");
        el.textContent = "Ticket time: " + formatElapsed(total);
    }

    function executionSessionIsActive(session) {
        var status = String((session && session.status) || "").toLowerCase();
        return status === "queued" || status === "running";
    }

    function executionSessionStatusClass(status) {
        status = String(status || "").toLowerCase();
        if (status === "completed") return "bg-green-500/15 text-green-300";
        if (status === "failed") return "bg-red-500/15 text-red-300";
        if (status === "running") return "bg-blue-500/15 text-blue-300";
        if (status === "queued") return "bg-amber-500/15 text-amber-200";
        return "bg-white/10 text-gray-300";
    }

    function executionSessionByTicketId(ticketId) {
        var id = String(ticketId || "");
        return (latestWorkflowExecutionSessions || []).filter(function (session) {
            return String(session.ticket_id || "") === id;
        })[0] || null;
    }

    function activeExecutionSessionByTicketId(ticketId) {
        var id = String(ticketId || "");
        return (latestWorkflowExecutionSessions || []).filter(function (session) {
            return String(session.ticket_id || "") === id && executionSessionIsActive(session);
        })[0] || null;
    }

    function executionSessionOutputText(session) {
        var packet = session && session.output_packet;
        if (!packet || typeof packet !== "object") return "";
        return packet.output || packet.error || packet.summary || "";
    }

    function executionSessionInstructionPreview(session) {
        return (session && (session.instruction || (session.input_packet && session.input_packet.instruction))) || "";
    }

    function executionSessionRuntimeSnapshot(session) {
        var inputPacket = session && session.input_packet;
        if (inputPacket && typeof inputPacket === "object" && inputPacket.runtime_snapshot) {
            return inputPacket.runtime_snapshot;
        }
        var outputPacket = session && session.output_packet;
        if (outputPacket && typeof outputPacket === "object" && outputPacket.runtime_snapshot) {
            return outputPacket.runtime_snapshot;
        }
        return null;
    }

    function executionSessionThreadId(session) {
        var packet = session && session.input_packet;
        if (packet && typeof packet === "object") {
            if (packet.external_thread_id) return String(packet.external_thread_id);
            if (packet.thread_id) return String(packet.thread_id);
        }
        var events = Array.isArray(session && session.events) ? session.events : [];
        for (var i = events.length - 1; i >= 0; i--) {
            var payload = events[i] && events[i].payload;
            if (!payload || typeof payload !== "object") continue;
            if (payload.external_thread_id) return String(payload.external_thread_id);
            if (payload.thread_id) return String(payload.thread_id);
            if (payload.payload && typeof payload.payload === "object") {
                if (payload.payload.external_thread_id) return String(payload.payload.external_thread_id);
                if (payload.payload.thread_id) return String(payload.payload.thread_id);
            }
        }
        return "";
    }

    function executionSessionContextSummary(session) {
        var packet = session && session.input_packet;
        if (!packet || typeof packet !== "object") return "";
        var parts = [];
        if (packet.project_name) parts.push("Project: " + packet.project_name);
        if (packet.ticket_title) parts.push("Ticket: " + packet.ticket_title);
        if (packet.workflow_id) parts.push("Workflow #" + packet.workflow_id);
        if (packet.run_id) parts.push("Run #" + packet.run_id);
        if (packet.step_id) parts.push("Step #" + packet.step_id);
        if (packet.complexity) parts.push("Complexity: " + packet.complexity);
        return parts.join(" | ");
    }

    function renderWorkflowCliSessionThread(sessions) {
        var list = document.getElementById("wf-cli-session-thread-list");
        if (!list) return;
        sessions = Array.isArray(sessions) ? sessions.slice() : [];
        sessions.sort(function (a, b) {
            return new Date(a.started_at || 0).getTime() - new Date(b.started_at || 0).getTime();
        });
        if (!sessions.length) {
            list.innerHTML = '<p class="wf-cli-session-thread-empty">No workflow-linked CLI session activity yet.</p>';
            return;
        }
        list.innerHTML = sessions.map(function (session) {
            var packet = session && session.input_packet && typeof session.input_packet === "object" ? session.input_packet : {};
            var started = session.started_at ? new Date(session.started_at).toLocaleString() : "";
            var backend = session.backend_id || session.route_backend || packet.backend_id || "backend";
            var model = session.model || session.selected_model || packet.model || "auto";
            var threadId = executionSessionThreadId(session);
            var instruction = executionSessionInstructionPreview(session);
            var output = executionSessionOutputText(session) || session.error || "";
            var contextSummary = executionSessionContextSummary(session);
            var events = Array.isArray(session.events) ? session.events.slice(-4) : [];
            var ticketTitle = session.ticket_title || packet.ticket_title || (session.ticket_id ? ("Ticket #" + session.ticket_id) : "Workflow session");
            return '<div class="wf-cli-session-thread-card">' +
                '<div class="wf-cli-session-thread-head">' +
                    '<div class="min-w-0">' +
                        '<div class="wf-cli-session-thread-title">' + esc(ticketTitle) + '</div>' +
                        (started ? '<div class="text-[11px] text-gray-500 mt-1">' + esc(started) + '</div>' : '') +
                    '</div>' +
                    '<span class="text-[11px] px-1.5 py-0.5 rounded ' + executionSessionStatusClass(session.status || "") + '">' + esc(session.status || "session") + '</span>' +
                '</div>' +
                '<div class="wf-cli-session-thread-meta">' +
                    '<span class="wf-cli-session-thread-chip">CLI: ' + esc(backend) + '</span>' +
                    '<span class="wf-cli-session-thread-chip">Model: ' + esc(model) + '</span>' +
                    '<span class="wf-cli-session-thread-chip">Session #' + esc(session.id) + '</span>' +
                    (threadId ? '<span class="wf-cli-session-thread-chip">Thread: ' + esc(threadId) + '</span>' : '') +
                '</div>' +
                (instruction ? '<div class="wf-cli-session-thread-block"><span class="wf-cli-session-thread-label">Submitted / dispatched prompt</span><p class="wf-cli-session-thread-text">' + esc(instruction) + '</p></div>' : '') +
                (contextSummary ? '<div class="wf-cli-session-thread-block wf-cli-session-thread-block--context"><span class="wf-cli-session-thread-label">Injected workflow context</span><p class="wf-cli-session-thread-text">' + esc(contextSummary) + '</p></div>' : '') +
                (output ? '<div class="wf-cli-session-thread-block wf-cli-session-thread-block--output"><span class="wf-cli-session-thread-label">Output / result</span><p class="wf-cli-session-thread-text">' + esc(output) + '</p></div>' : '') +
                (events.length ? '<div class="wf-cli-session-thread-events">' + events.map(function (event) {
                    return '<div class="wf-cli-session-thread-event"><strong>' + esc(event.event_type || "event") + '</strong>' +
                        (event.status ? ' <span class="text-gray-500">/ ' + esc(event.status) + '</span>' : '') +
                        (event.message ? '<div class="mt-1 whitespace-pre-wrap">' + esc(event.message) + '</div>' : '') +
                    '</div>';
                }).join("") + '</div>' : '') +
            '</div>';
        }).join("");
    }

    function renderRuntimeSnapshot(snapshot) {
        if (!snapshot || typeof snapshot !== "object") return "";
        var sessions = Array.isArray(snapshot.sessions) ? snapshot.sessions : [];
        var durable = Array.isArray(snapshot.durable_sessions) ? snapshot.durable_sessions : [];
        var urls = Array.isArray(snapshot.urls) ? snapshot.urls : [];
        var activeCount = snapshot.active_terminal_count != null ? snapshot.active_terminal_count : sessions.length;
        var urlChips = urls.length ? urls.slice(0, 4).map(function (item) {
            var url = item && item.url ? String(item.url) : "";
            if (!url) return "";
            return '<span class="rounded bg-green-500/10 border border-green-500/30 px-1.5 py-0.5 text-[11px] text-green-200 font-mono">' + esc(url) + '</span>';
        }).join("") : '<span class="text-[11px] text-gray-500">No app URL detected yet</span>';
        var rows = (sessions.length ? sessions : durable).slice(0, 4).map(function (runtime) {
            var status = runtime.status || (runtime.alive ? "running" : "unknown");
            var command = runtime.command || "";
            var pid = runtime.pid ? ("PID " + runtime.pid) : "No PID";
            var cwd = runtime.cwd || "";
            return '<div class="rounded border border-white/10 bg-black/15 px-2 py-1.5">' +
                '<div class="flex items-center gap-2 min-w-0">' +
                    '<span class="rounded bg-blue-500/15 px-1.5 py-0.5 text-[10px] text-blue-200">' + esc(status) + '</span>' +
                    '<span class="text-[11px] text-gray-400">' + esc(pid) + '</span>' +
                    '<span class="text-[11px] text-gray-500 truncate">' + esc(runtime.purpose || "runtime") + '</span>' +
                '</div>' +
                (command ? '<div class="mt-1 text-[11px] text-gray-300 font-mono truncate">' + esc(command) + '</div>' : '') +
                (cwd ? '<div class="mt-0.5 text-[10px] text-gray-600 font-mono truncate">' + esc(cwd) + '</div>' : '') +
            '</div>';
        }).join("");
        return '<div class="rounded border border-green-500/20 bg-green-500/5 p-3">' +
            '<div class="flex items-center justify-between gap-3 mb-2">' +
                '<p class="text-[11px] uppercase tracking-wide text-green-200">Project runtime</p>' +
                '<span class="text-[11px] text-gray-400">' + esc(activeCount) + ' active terminal' + (activeCount === 1 ? "" : "s") + '</span>' +
            '</div>' +
            '<div class="flex flex-wrap gap-1.5 mb-2">' + urlChips + '</div>' +
            (rows ? '<div class="space-y-1.5">' + rows + '</div>' : '<div class="text-xs text-gray-500">No Decisions-owned project terminal was running when this step started.</div>') +
            '<p class="mt-2 text-[11px] text-gray-500">' + esc(snapshot.safe_restart_policy || "The workflow engine reuses active project runtimes and only restarts Decisions-owned terminals.") + '</p>' +
        '</div>';
    }

    function startExecutionSessionPolling() {
        if (executionSessionPollTimer) return;
        executionSessionPollTimer = setInterval(function () {
            loadWorkflowExecutionSessions({ quiet: true });
        }, 3000);
    }

    function stopExecutionSessionPolling() {
        if (executionSessionPollTimer) {
            clearInterval(executionSessionPollTimer);
            executionSessionPollTimer = null;
        }
    }

    function stopWorkflowRealtime() {
        stopPolling();
        stopExecutionSessionPolling();
        stopVersionPolling();
        if (wsReconnectTimer) {
            clearTimeout(wsReconnectTimer);
            wsReconnectTimer = null;
        }
        if (ws) {
            try { ws.onopen = null; ws.onmessage = null; ws.onerror = null; ws.onclose = null; ws.close(); } catch (e) {}
            ws = null;
        }
    }

    function resumeWorkflowRealtime() {
        connectWebSocket();
        startVersionPolling();
        if (currentWorkflowId) {
            checkActiveRun();
            if (workflowActiveDetailTab() === "runs") {
                loadWorkflowExecutionSessions({ quiet: true });
            }
        }
    }

    function syncExecutionSessionPolling() {
        if ((latestWorkflowExecutionSessions || []).some(executionSessionIsActive)) {
            startExecutionSessionPolling();
        } else {
            stopExecutionSessionPolling();
        }
    }

    function runSourceText(r) {
        if (!r) return "Manual";
        if (r.source_label) return r.source_label;
        var source = String(r.source_type || "").replace(/_/g, " ").trim();
        return source ? source.charAt(0).toUpperCase() + source.slice(1) : "Manual";
    }

    function runMetaText(r, fallbackWorkflowName) {
        r = r || {};
        return {
            boardText: r.board_name || (r.board_id ? ("Board #" + r.board_id) : "No board"),
            ticketText: r.ticket_title || (r.ticket_id ? ("Ticket #" + r.ticket_id) : "No ticket"),
            projectText: r.project_name || (r.project_id ? ("Project #" + r.project_id) : "No project"),
            sourceText: runSourceText(r),
            workflowText: r.workflow_name || fallbackWorkflowName || (r.workflow_id ? ("Workflow #" + r.workflow_id) : "")
        };
    }

    function workflowQueueTicketById(ticketId) {
        if (ticketId == null || ticketId === "") return null;
        return (workflowQueueTickets || []).filter(function (ticket) {
            return ticket && String(ticket.id) === String(ticketId);
        })[0] || null;
    }

    function workflowTicketLabel(ticketId, fallbackTitle) {
        var ticket = workflowQueueTicketById(ticketId);
        if (ticket && ticket.title) return ticket.title;
        if (fallbackTitle) return fallbackTitle;
        return ticketId ? ("Ticket #" + ticketId) : "";
    }

    function isRunActiveForTicketContext(run) {
        if (!run) return false;
        var status = String(run.status || "").toLowerCase();
        return status === "running" || status === "waiting";
    }

    function loopTicketMetricBit(ticket, key, label) {
        var value = ticket && ticket[key];
        return value ? (label + value) : "";
    }

    function loopRunBoardBit(run, mode) {
        var meta = runMetaText(run, currentWorkflow && currentWorkflow.name);
        if (mode === "feed") return "";
        if (meta.boardText === "No board") return "";
        return meta.boardText;
    }

    function loopRunIdBit(run) {
        return run.id ? ("Run #" + run.id) : "";
    }

    function loopRunStepBit(run) {
        if (run.current_step_name) return run.current_step_name;
        return run.current_step_id ? ("Step #" + run.current_step_id) : "";
    }

    function loopRunStepPosition(run) {
        var steps = currentWorkflow && Array.isArray(currentWorkflow.steps) ? currentWorkflow.steps : [];
        if (!run || run.current_step_id == null) return "";
        var index = steps.findIndex(function (step) {
            return String(step.id) === String(run.current_step_id);
        });
        return index >= 0 ? ("Step " + (index + 1) + " of " + steps.length) : "";
    }

    function selectedBoardLabel() {
        var selected = getSelectedWorkflowBoardOption();
        return selected && selected.name ? selected.name : "the selected board";
    }

    function workflowBoardOptionForRun(run) {
        if (!run) return null;
        return (workflowBoardOptions || []).filter(function (option) {
            var localId = workflowBoardLocalId(option);
            if (localId && run.board_id != null && String(localId) === String(run.board_id)) return true;
            return option.name && run.board_name && String(option.name).toLowerCase() === String(run.board_name).toLowerCase();
        })[0] || null;
    }

    function focusWorkflowRunBoard(run) {
        var option = workflowBoardOptionForRun(run);
        var select = document.getElementById("wf-board-select");
        if (!option || !select) {
            snack("The running board is not available in this board selector", "error");
            return;
        }
        select.value = option.value;
        try { localStorage.setItem("wf_board_selected", option.value); } catch (e) {}
        loadWorkflowBoardTickets(option.value);
        if (run.ticket_id) {
            selectedWorkflowQueueTicketId = String(run.ticket_id);
            workflowRunsFilterTicketId = selectedWorkflowQueueTicketId;
        }
        renderLoopRunTicketContext();
    }

    function loopRunTicketMetaBits(run, ticket, mode) {
        return [
            loopRunIdBit(run),
            workflowRunStatusLabel(run.status),
            loopRunStepPosition(run),
            loopTicketMetricBit(ticket, "priority", "Priority "),
            loopTicketMetricBit(ticket, "complexity", "Complexity "),
            loopRunBoardBit(run, mode)
        ].filter(Boolean);
    }

    function loopQueuedActionHtml(run) {
        if (!run.ticket_id) return "";
        return '<button type="button" class="wf-loop-start-ticket px-3 py-1.5 rounded bg-[#f97316] text-white text-xs font-semibold hover:bg-[#ea580c]" data-ticket-id="' + esc(run.ticket_id) + '">Start workflow</button>';
    }

    function loopWaitingActionHtml(run) {
        if (!run.id) return "";
        return '<button type="button" class="wf-loop-continue-ticket px-3 py-1.5 rounded bg-amber-500 text-[#15182d] text-xs font-semibold hover:bg-amber-400" data-workflow-id="' + esc(run.workflow_id || currentWorkflowId) + '" data-run-id="' + esc(run.id) + '">Review &amp; continue</button>';
    }

    function loopFinishedActionHtml(run) {
        if (!run.id) return "";
        return '<button type="button" class="wf-loop-run-again px-3 py-1.5 rounded border border-[#f97316]/60 text-[#f97316] text-xs hover:bg-[#f97316]/10" data-ticket-id="' + esc(run.ticket_id || "") + '">Run again</button>';
    }

    function loopRunningActionHtml() {
        return '<span class="wf-loop-running-label text-xs text-sky-300">Executing now</span>';
    }

    function loopRunTicketActionHtml(run, mode) {
        if (mode !== "main") return "";
        var status = String(run.status || "queued").toLowerCase();
        var builders = {
            queued: loopQueuedActionHtml,
            waiting: loopWaitingActionHtml,
            running: loopRunningActionHtml
        };
        return (builders[status] || loopFinishedActionHtml)(run);
    }

    function loopRunTicketContextHtml(run, mode) {
        if (!run || !(run.ticket_id || run.ticket_title)) return "";
        var ticket = workflowQueueTicketById(run.ticket_id);
        var title = workflowTicketLabel(run.ticket_id, run.ticket_title);
        var bits = loopRunTicketMetaBits(run, ticket, mode);
        var actions = loopRunTicketActionHtml(run, mode);
        var meta = runMetaText(run, currentWorkflow && currentWorkflow.name);
        var isActive = isRunActiveForTicketContext(run);
        var mismatch = isActive && !workflowRunMatchesSelectedBoard(run);
        var route = run.execution_route || {};
        var routeLabel = [route.backend, route.model_provider, route.model].filter(Boolean).join(" / ");
        var heartbeatAge = run.heartbeat_age_seconds == null ? null : Math.max(0, parseInt(run.heartbeat_age_seconds, 10) || 0);
        var heartbeatText = heartbeatAge == null ? "" : (heartbeatAge < 15 ? "Heartbeat now" : ("Heartbeat " + formatElapsed(heartbeatAge) + " ago"));
        if (mode === "feed") {
            return '<div class="wf-loop-decision-context">' +
                '<div class="wf-loop-ticket-kicker"><span>' + esc(isActive ? "Current execution" : "Run context") + '</span></div>' +
                '<div class="wf-loop-ticket-title">' + esc(run.status_summary || loopRunStepBit(run) || title) + '</div>' +
                '<div class="wf-loop-ticket-meta">' + [workflowRunStatusLabel(run.status), routeLabel, heartbeatText].filter(Boolean).map(function (bit) {
                    return '<span>' + esc(bit) + '</span>';
                }).join("") + '</div>' +
            '</div>';
        }
        return '' +
            '<div class="wf-loop-run-header">' +
                '<div class="wf-loop-run-header-main">' +
                    '<div class="wf-loop-ticket-kicker"><span>' + esc(isActive ? "Active workflow run" : "Selected ticket") + '</span></div>' +
                    '<div class="wf-loop-run-breadcrumb">' +
                        '<span>' + esc(meta.projectText) + '</span><b>›</b><span>' + esc(meta.boardText) + '</span><b>›</b>' +
                        '<strong title="' + esc(title) + '">' + esc(title) + '</strong>' +
                    '</div>' +
                    '<div class="wf-loop-ticket-meta">' + bits.slice(0, 7).map(function (bit) {
                        return '<span>' + esc(bit) + '</span>';
                    }).join("") + '</div>' +
                '</div>' +
                '<div class="wf-loop-run-header-route">' +
                    (routeLabel ? '<span class="wf-loop-run-route-label">' + esc(routeLabel) + '</span>' : '') +
                    (heartbeatText ? '<span class="wf-loop-run-heartbeat">● ' + esc(heartbeatText) + '</span>' : '') +
                    (actions ? '<div class="wf-loop-ticket-actions">' + actions + '</div>' : '') +
                '</div>' +
            '</div>' +
            (mismatch ? '<div class="wf-loop-board-mismatch">' +
                '<span>You are viewing tickets for <strong>' + esc(selectedBoardLabel()) + '</strong>, while this run belongs to <strong>' + esc(meta.boardText) + '</strong>.</span>' +
                '<button type="button" class="wf-loop-focus-run-board" data-run-id="' + esc(run.id || "") + '">Show running project tickets</button>' +
            '</div>' : '');
    }

    function selectedLoopRunContext() {
        // Live execution is authoritative in the Loop view. Ticket browsing is
        // allowed to remain on another board, but it must never replace the run
        // identity or activity with an unrelated queued ticket.
        var workflowRun = currentWorkflowActiveRun();
        if (workflowRun) return workflowRun;
        var selectedId = selectedWorkflowQueueTicketId;
        var contextRun = loopFeedContextRun() || (selectedId ? activeRunByTicketId(selectedId) : null);
        if (contextRun) return contextRun;
        return queuedLoopRunContext(workflowQueueTicketById(selectedId));
    }

    function queuedLoopRunContext(ticket) {
        if (!ticket) return null;
        return {
            ticket_id: ticket.id,
            ticket_title: ticket.title,
            status: "queued",
            project_id: ticket.linked_project_id,
            project_name: ticket.project_name,
            board_id: ticket.board_id,
            board_name: ticket.board_name,
            workflow_id: currentWorkflowId
        };
    }

    function renderLoopTicketContextElement(element, contextRun, mode) {
        if (!element) return;
        element.classList.toggle("hidden", !contextRun);
        element.innerHTML = contextRun ? loopRunTicketContextHtml(contextRun, mode) : "";
    }

    function bindLoopTicketContextActions(mainEl) {
        var startBtn = mainEl.querySelector(".wf-loop-start-ticket, .wf-loop-run-again");
        if (startBtn) startBtn.onclick = function () { openWorkflowRunPreview(startBtn.dataset.ticketId); };
        var continueBtn = mainEl.querySelector(".wf-loop-continue-ticket");
        if (continueBtn) continueBtn.onclick = function () {
            continueWorkflowRun(continueBtn.dataset.workflowId, continueBtn.dataset.runId, { input: "yes, go ahead" });
        };
        var focusBoardBtn = mainEl.querySelector(".wf-loop-focus-run-board");
        if (focusBoardBtn) focusBoardBtn.onclick = function () {
            focusWorkflowRunBoard(runRecordById(focusBoardBtn.dataset.runId) || currentWorkflowActiveRun());
        };
    }

    function renderLoopRunTicketContext() {
        var mainEl = document.getElementById("wf-loop-run-ticket-context");
        var contextRun = selectedLoopRunContext();
        renderLoopTicketContextElement(mainEl, contextRun, "main");
        renderLoopTicketContextElement(document.getElementById("wf-loop-feed-ticket-context"), contextRun, "feed");
        if (contextRun && mainEl) bindLoopTicketContextActions(mainEl);
    }

    function workflowHasActiveRuns() {
        return (latestActiveRuns || []).some(function (r) {
            return currentWorkflowId && r && String(r.workflow_id) === String(currentWorkflowId);
        });
    }

    function currentWorkflowActiveRun(activeRuns) {
        activeRuns = activeRuns || latestActiveRuns || [];
        return activeRuns.filter(function (r) {
            return currentWorkflowId && r && String(r.workflow_id) === String(currentWorkflowId) &&
                (r.status === "running" || r.status === "waiting");
        })[0] || null;
    }

    var lastAutoAdvanceSnackRunId = null;

    function renderWorkflowRunBar(activeRuns) {
        var bar = document.getElementById("wf-run-bar");
        if (!bar) return;
        var run = (activeRuns || []).filter(function (r) {
            return currentWorkflowId && r && String(r.workflow_id) === String(currentWorkflowId);
        })[0] || null;
        if (run && run.auto_queued_from_run_id && run.id !== lastAutoAdvanceSnackRunId) {
            lastAutoAdvanceSnackRunId = run.id;
            snack("Starting next ticket in queue", "info");
        }
        bar.classList.add("hidden");
        bar.innerHTML = "";
    }

    function normalizedRunSettings(data) {
        var raw = data && data.run_settings;
        var settings = raw && typeof raw === "object" ? raw : {};
        return {
            execution_mode: settings.execution_mode === "parallel" ? "parallel" : DEFAULT_RUN_SETTINGS.execution_mode,
            concurrency_scope: settings.concurrency_scope === "workflow" ? "workflow" : DEFAULT_RUN_SETTINGS.concurrency_scope,
            max_parallel_tickets: Math.max(1, Math.min(12, parseInt(settings.max_parallel_tickets || DEFAULT_RUN_SETTINGS.max_parallel_tickets, 10) || DEFAULT_RUN_SETTINGS.max_parallel_tickets)),
            branch_per_ticket: settings.branch_per_ticket !== false,
            auto_route_models: settings.auto_route_models !== false,
            free_only: !!settings.free_only,
            prefer_local: settings.prefer_local !== false,
            chosen_models: workflowCliNormalizeChosenModels(settings.chosen_models || [])
        };
    }

    function collectRunSettings() {
        return {
            execution_mode: (document.getElementById("wf-config-run-execution-mode") || {}).value || DEFAULT_RUN_SETTINGS.execution_mode,
            concurrency_scope: (document.getElementById("wf-config-run-concurrency-scope") || {}).value || DEFAULT_RUN_SETTINGS.concurrency_scope,
            max_parallel_tickets: Math.max(1, Math.min(12, parseInt((document.getElementById("wf-config-run-max-parallel") || {}).value || DEFAULT_RUN_SETTINGS.max_parallel_tickets, 10) || DEFAULT_RUN_SETTINGS.max_parallel_tickets)),
            branch_per_ticket: !!((document.getElementById("wf-config-run-branch-per-ticket") || {}).checked),
            auto_route_models: !!((document.getElementById("wf-config-run-auto-route-models") || {}).checked),
            free_only: !!((document.getElementById("wf-config-run-free-only") || {}).checked),
            prefer_local: !!((document.getElementById("wf-config-run-prefer-local") || {}).checked),
            chosen_models: workflowCliNormalizeChosenModels(_wfCliChosenModels)
        };
    }

    function renderRunSettings(data) {
        var settings = normalizedRunSettings(data || currentWorkflow || {});
        var modeEl = document.getElementById("wf-config-run-execution-mode");
        var scopeEl = document.getElementById("wf-config-run-concurrency-scope");
        var maxEl = document.getElementById("wf-config-run-max-parallel");
        var branchEl = document.getElementById("wf-config-run-branch-per-ticket");
        var autoRouteEl = document.getElementById("wf-config-run-auto-route-models");
        var freeOnlyEl = document.getElementById("wf-config-run-free-only");
        var preferLocalEl = document.getElementById("wf-config-run-prefer-local");
        var noteEl = document.getElementById("wf-config-run-lock-note");
        var panelEl = document.getElementById("wf-config-run-settings-panel");
        if (!modeEl || !scopeEl || !maxEl || !branchEl) return;
        modeEl.value = settings.execution_mode;
        scopeEl.value = settings.concurrency_scope;
        maxEl.value = settings.max_parallel_tickets;
        branchEl.checked = !!settings.branch_per_ticket;
        if (autoRouteEl) autoRouteEl.checked = !!settings.auto_route_models;
        if (freeOnlyEl) freeOnlyEl.checked = !!settings.free_only;
        if (preferLocalEl) preferLocalEl.checked = !!settings.prefer_local;
        _wfCliChosenModels = workflowCliNormalizeChosenModels(settings.chosen_models || []);
        renderWorkflowCliChosenModels();
        var locked = workflowHasActiveRuns();
        if (panelEl) {
            panelEl.classList.toggle("is-locked", locked);
        }
        document.querySelectorAll(".wf-config-run-setting").forEach(function (el) { el.disabled = locked; });
        if (noteEl) {
            noteEl.textContent = locked ? "Locked while this workflow has active runs." : "Controls how queued tickets are scheduled before a run starts.";
            noteEl.className = "text-xs mt-0.5 " + (locked ? "text-amber-300" : "text-gray-500");
        }
    }

    function refreshWorkflowConfigPanel() {
        syncWorkflowConfigTabBodies();
        ensureGlobalConfigExecutionRoutesShell();
        return refreshWorkflowGlobalExecutionPanel().then(function () {
            if (currentWorkflowId) {
                renderRunSettings(currentWorkflow);
                renderContextRules(currentWorkflow || {});
            }
        });
    }

    function saveWorkflowRunSettings() {
        if (!currentWorkflowId || workflowHasActiveRuns()) return Promise.resolve();
        var settings = collectRunSettings();
        return api("PATCH", "/workflows/" + currentWorkflowId, { run_settings: settings })
            .then(function () {
                if (currentWorkflow) currentWorkflow.run_settings = settings;
            });
    }

    window.refreshWorkflowConfigPanel = refreshWorkflowConfigPanel;
    window.saveWorkflowRunSettings = saveWorkflowRunSettings;

    function colorForBoard(boardId, index) {
        var palette = ["#22c55e", "#06b6d4", "#3b82f6", "#8b5cf6", "#ec4899", "#f59e0b", "#ef4444", "#14b8a6"];
        var n = parseInt(boardId, 10);
        if (!isNaN(n) && isFinite(n)) return palette[Math.abs(n) % palette.length];
        return palette[index % palette.length];
    }

    function renderBoardConsumers(activeRuns) {
        var el = document.getElementById("wf-board-consumers");
        if (!el) return;
        var runs = Array.isArray(activeRuns) ? activeRuns : [];
        var scoped = runs.filter(function (r) {
            return currentWorkflowId && String(r.workflow_id) === String(currentWorkflowId);
        });
        var seen = {};
        var boards = [];
        scoped.forEach(function (r) {
            var bid = r && r.board_id;
            if (!bid || seen[bid]) return;
            seen[bid] = true;
            boards.push({
                id: bid,
                name: r.board_name || ("Board #" + bid)
            });
        });
        if (!boards.length) {
            el.classList.add("hidden");
            el.innerHTML = "";
            return;
        }
        var dots = boards.slice(0, 6).map(function (b, idx) {
            var color = colorForBoard(b.id, idx);
            return '<span title="' + esc(b.name) + '" class="inline-block w-2.5 h-2.5 rounded-full border border-black/20" style="background:' + color + ';"></span>';
        }).join("");
        var extra = boards.length > 6 ? ('<span class="text-[10px] text-gray-300">+' + (boards.length - 6) + '</span>') : "";
        el.className = "inline-flex items-center gap-1 px-2 py-1 rounded border border-white/15 bg-white/5";
        el.innerHTML = '<span class="text-[10px] text-gray-300">Boards</span>' + dots + extra + '<span class="text-[10px] text-white/90 ml-0.5">' + boards.length + '</span>';
    }

    function loadActiveRuns() {
        var listEl = document.getElementById("wf-active-runs-list");
        var emptyEl = document.getElementById("wf-active-runs-empty");
        var ticketsListEl = document.getElementById("wf-workflow-tickets-list");
        var stopAllBtn = document.getElementById("wf-stop-reset-btn");
        if (!listEl || !emptyEl || !ticketsListEl) return Promise.resolve();
        var query = "/workflows/active-runs?limit=50";
        if (activeRunsScope === "current" && currentWorkflowId) {
            query += "&workflow_id=" + encodeURIComponent(currentWorkflowId);
        }
        return api("GET", query).then(function (runs) {
            latestActiveRuns = Array.isArray(runs) ? runs : [];
            var activeCurrentWorkflowRun = currentWorkflowActiveRun(latestActiveRuns);
            if (
                activeCurrentWorkflowRun &&
                !workflowBoardSelectionExplicit &&
                !workflowRunMatchesSelectedBoard(activeCurrentWorkflowRun) &&
                workflowBoardOptionForRun(activeCurrentWorkflowRun)
            ) {
                focusWorkflowRunBoard(activeCurrentWorkflowRun);
            }
            var stateByWorkflow = {};
            latestActiveRuns.forEach(function (r) {
                if (!r || !r.workflow_id) return;
                var prev = stateByWorkflow[r.workflow_id];
                // waiting outranks running for stronger attention signal
                if (!prev || prev === "running" || r.status === "waiting") {
                    if (r.status === "waiting" || r.status === "running") {
                        stateByWorkflow[r.workflow_id] = r.status;
                    }
                }
            });
            workflowRuntimeStateById = Object.keys(stateByWorkflow).reduce(function (acc, k) {
                acc[k] = { status: stateByWorkflow[k] };
                return acc;
            }, {});
            renderRunSettings(currentWorkflow);
            renderBoardConsumers(latestActiveRuns);
            renderRunCommandCenter(latestActiveRuns);
            renderWorkflowRunBar(latestActiveRuns);
            renderLoopRunTicketContext();
            syncSteeringRunSelect();
            syncLoopFeedRunSelect();
            loadLoopActivityFeed({ quiet: true });
            if (workflowRunsSubtab === "memory") loadWorkflowSteeringMemory({ quiet: true });
            if (workflowRunsSubtab === "timeline") loadOrchestratorTimeline({ quiet: true });
            renderWorkflowTickets(workflowQueueTickets);
            renderWorkflowBoardTimeTotal();
            ensureWorkflowTicketTimerTick();
            var nextActiveTicketIds = latestActiveRuns
                .filter(function (r) {
                    return r && r.ticket_id && (r.status === "running" || r.status === "waiting");
                })
                .map(function (r) { return String(r.ticket_id); });
            workflowActiveTicketIdsSnapshot.forEach(function (ticketId) {
                if (nextActiveTicketIds.indexOf(ticketId) !== -1) return;
                fetchWorkflowQueueTicketRecord(ticketId).then(function (ticket) {
                    if (!ticket || !ticket.id) return;
                    var idx = workflowQueueTickets.findIndex(function (item) {
                        return String(item.id) === String(ticket.id);
                    });
                    if (idx < 0) return;
                    workflowQueueTickets[idx].time_spent = ticket.time_spent || workflowQueueTickets[idx].time_spent;
                    delete workflowTicketPendingRunStartedAt[String(ticket.id)];
                    renderWorkflowTickets(workflowQueueTickets);
                }).catch(function () {});
            });
            workflowActiveTicketIdsSnapshot = nextActiveTicketIds;
            if (stopAllBtn) {
                var hasActiveCurrentWorkflowRuns = latestActiveRuns.some(function (r) {
                    return currentWorkflowId && String(r.workflow_id) === String(currentWorkflowId);
                });
                stopAllBtn.classList.toggle("hidden", !hasActiveCurrentWorkflowRuns);
            }
            syncWorkflowRunsTabVisibility();
            renderWorkflowRunBar(latestActiveRuns);
            updateWorkflowTabRunControls(latestActiveRuns);
            var hasActiveCurrentWorkflowRun = latestActiveRuns.some(function (r) {
                return currentWorkflowId && String(r.workflow_id) === String(currentWorkflowId) &&
                    (r.status === "running" || r.status === "waiting");
            });
            if (hasActiveCurrentWorkflowRun) startPolling();
            else stopPolling();
            if (!latestActiveRuns.length) {
                listEl.innerHTML = "";
                emptyEl.classList.remove("hidden");
                return;
            }
            emptyEl.classList.add("hidden");
            listEl.innerHTML = latestActiveRuns.map(function (r) {
                var isCurrentWorkflow = currentWorkflowId && String(currentWorkflowId) === String(r.workflow_id);
                var statusColor = r.status === "waiting" ? "text-amber-300 bg-amber-600/20" : "text-blue-300 bg-blue-600/20";
                var phase = r.phase ? String(r.phase) : "planning";
                var meta = runMetaText(r);
                var boardText = meta.boardText;
                var ticketText = meta.ticketText;
                var projectText = meta.projectText;
                var sourceText = meta.sourceText;
                var stepText = r.status_summary || r.current_step_name || (r.current_step_id ? ("Step #" + r.current_step_id) : "Starting");
                var recentStepNames = workflowCleanStringList(r.recent_step_names).filter(function (name) {
                    return name && name !== stepText;
                }).slice(0, 4);
                var recentStepsHtml = recentStepNames.length
                    ? '<div class="md:col-span-2"><span class="text-gray-500">Recent steps:</span> <span class="text-gray-300">' + esc(recentStepNames.join(" → ")) + '</span></div>'
                    : '';
                var workflowText = r.execution_kind === "development"
                    ? "Direct Development task"
                    : (meta.workflowText || ("Workflow #" + r.workflow_id));
                var routeCard = renderRouteCard(r.execution_route || {}, {
                    pendingApproval: r.pending_route_approval && Object.keys(r.pending_route_approval || {}).length,
                    skills: workflowCleanStringList(r.current_step_skills).concat(workflowCleanStringList((r.execution_route || {}).skills)),
                    tools: workflowCleanStringList(r.current_step_tools)
                        .concat(workflowCleanStringList((r.execution_route || {}).tools))
                        .concat(workflowCleanStringList(r.recent_step_tools)),
                    context: workflowCleanStringList(r.current_step_context)
                        .concat(workflowCleanStringList((r.execution_route || {}).context))
                        .concat(workflowCleanStringList(r.recent_step_context))
                });
                var loopBadge = r.loop_label
                    ? '<span class="text-xs px-1.5 py-0.5 rounded bg-purple-600/20 text-purple-200">' + esc(r.loop_label) + '</span>'
                    : '';
                var groupSize = parseInt(r.ticket_group_size, 10) || 0;
                var groupPosition = (parseInt(r.ticket_group_index, 10) || 0) + 1;
                var groupBadge = r.ticket_group_id && groupSize > 1
                    ? '<span class="text-xs px-1.5 py-0.5 rounded bg-cyan-600/20 text-cyan-200">Group ' + esc(groupPosition) + '/' + esc(groupSize) + '</span>'
                    : '';
                var rowCls = "rounded px-3 py-2 border border-white/10 " + (isCurrentWorkflow ? "wf-live-run" : "bg-[#152054]/50");
                var waitingKind = r.waiting_kind || "";
                var hasDecision = r.approval_decision && r.approval_decision.title;
                var continueLabel = waitingKind === "ide_handoff"
                    ? "Report CLI complete"
                    : (waitingKind === "route_approval" || waitingKind === "provider_preflight" ? "Review route" : (hasDecision ? "Yes, go ahead" : "Continue"));
                var decisionCard = (r.status === "waiting" && hasDecision)
                    ? '<div class="mt-2">' + renderApprovalDecisionCard(r.approval_decision, {
                        showActions: true,
                        workflowId: r.workflow_id,
                        runId: r.id
                    }) + '</div>'
                    : '';
                var lastActivity = r.last_activity || {};
                var heartbeat = r.last_heartbeat || {};
                var heartbeatAge = r.heartbeat_age_seconds == null ? null : Math.max(0, parseInt(r.heartbeat_age_seconds, 10) || 0);
                var activityState = r.activity_state || "starting";
                var activityText = lastActivity.message || (lastActivity.event_type ? lastActivity.event_type.replace(/_/g, " ") : "");
                var activityHtml = activityText
                    ? '<div class="md:col-span-2"><span class="text-gray-500">Last activity:</span> <span class="text-gray-300">' + esc(activityText) + '</span>' +
                        (heartbeat.at ? ' <span class="text-emerald-300">· heartbeat ' + esc(new Date(heartbeat.at).toLocaleTimeString()) + '</span>' : '') + '</div>'
                    : '<div class="md:col-span-2 text-amber-300">Waiting for the first worker heartbeat…</div>';
                var contextTelemetry = r.latest_context_telemetry || {};
                var contextChars = Math.max(0, parseInt(contextTelemetry.total_chars, 10) || 0);
                var contextMax = Math.max(0, parseInt(contextTelemetry.max_chars, 10) || 0);
                var contextCounts = contextTelemetry.counts || {};
                var contextHtml = contextChars
                    ? '<div class="md:col-span-2"><span class="text-gray-500">Context packet:</span> <span class="text-gray-300">' +
                        esc(contextChars.toLocaleString()) + (contextMax ? (' / ' + esc(contextMax.toLocaleString())) : '') +
                        ' chars · ' + esc(parseInt(contextCounts.artifact_refs, 10) || 0) + ' artifact refs · ' +
                        esc(parseInt(contextCounts.memory_facts, 10) || 0) + ' relevant memory facts</span></div>'
                    : '';
                if (activityState === "stalled" || activityState === "stale") {
                    activityHtml += '<div class="md:col-span-2 text-red-300">Worker heartbeat overdue by ' + esc(formatElapsed(heartbeatAge)) + '. You can stop the run or wait for provider recovery.</div>';
                } else if (activityState === "delayed") {
                    activityHtml += '<div class="md:col-span-2 text-amber-300">Worker heartbeat delayed (' + esc(formatElapsed(heartbeatAge)) + ' ago); reconnect/recovery is still in progress.</div>';
                } else if (activityState === "no_heartbeat") {
                    activityHtml += '<div class="md:col-span-2 text-amber-300">No worker heartbeat has arrived after ' + esc(formatElapsed(r.elapsed_seconds)) + '.</div>';
                }
                var cancellationTarget = r.cancellation_target || {};
                var actions = '<details class="relative ml-auto wf-active-menu">' +
                    '<summary class="list-none cursor-pointer rounded px-2 py-1 text-gray-300 hover:bg-white/10" aria-label="Run actions">•••</summary>' +
                    '<div class="absolute right-0 z-30 mt-1 min-w-40 rounded border border-white/15 bg-[#111936] p-1 shadow-xl">' +
                        (r.open_url ? '<a class="block rounded px-3 py-2 text-xs text-gray-200 hover:bg-white/10" href="' + esc(r.open_url) + '">Open</a>' : '') +
                        (r.related_ticket_url ? '<a class="block rounded px-3 py-2 text-xs text-gray-200 hover:bg-white/10" href="' + esc(r.related_ticket_url) + '">Related ticket</a>' : '') +
                        (r.status === "waiting" ? (r.execution_kind === "development"
                            ? '<a class="block rounded px-3 py-2 text-xs text-amber-300 hover:bg-white/10" href="' + esc(r.open_url) + '">Continue / Respond</a>'
                            : '<button type="button" class="wf-active-continue block w-full rounded px-3 py-2 text-left text-xs text-amber-300 hover:bg-white/10" data-workflow-id="' + esc(r.workflow_id) + '" data-run-id="' + esc(r.id) + '" data-waiting-kind="' + esc(waitingKind) + '">' + esc(continueLabel) + '</button>') : '') +
                        '<button type="button" class="wf-active-stop block w-full rounded px-3 py-2 text-left text-xs text-red-400 hover:bg-red-500/20" data-cancel-url="' + esc(cancellationTarget.url || '') + '">Cancel</button>' +
                    '</div>' +
                '</details>';
                return '<div class="' + rowCls + '">' +
                    '<div class="flex items-center gap-2 mb-1">' +
                        '<span class="text-xs text-gray-400">Run #' + r.id + '</span>' +
                        '<span class="text-xs px-1.5 py-0.5 rounded ' + statusColor + '">' + esc(r.status) + '</span>' +
                        '<span class="text-xs px-1.5 py-0.5 rounded bg-green-600/20 text-green-300">' + esc(phase) + '</span>' +
                        loopBadge +
                        groupBadge +
                        '<span class="text-xs text-gray-500">Elapsed ' + esc(formatElapsed(r.elapsed_seconds)) + '</span>' +
                        actions +
                    '</div>' +
                    '<div class="grid grid-cols-1 md:grid-cols-2 gap-1 text-xs">' +
                        '<div><span class="text-gray-500">Board:</span> <span class="text-gray-200">' + esc(boardText) + '</span></div>' +
                        '<div><span class="text-gray-500">Ticket:</span> <span class="text-gray-200">' + esc(ticketText) + '</span></div>' +
                        '<div><span class="text-gray-500">Project:</span> <span class="text-gray-200">' + esc(projectText) + '</span></div>' +
                        '<div><span class="text-gray-500">Source:</span> <span class="text-gray-200">' + esc(sourceText) + '</span></div>' +
                        '<div><span class="text-gray-500">Workflow:</span> <span class="text-gray-200">' + esc(workflowText) + '</span></div>' +
                        '<div class="md:col-span-2"><span class="text-gray-500">Status:</span> <span class="text-gray-200">' + esc(stepText) + '</span></div>' +
                        (r.waiting_prompt && (r.stalled || r.waiting_kind === "restart_recovery") ? '<div class="md:col-span-2 text-amber-300">' + esc(r.waiting_prompt) + '</div>' : '') +
                        activityHtml +
                        contextHtml +
                        recentStepsHtml +
                    '</div>' +
                    '<div class="mt-2">' + routeCard + '</div>' +
                    decisionCard +
                '</div>';
            }).join("");
            listEl.querySelectorAll(".wf-active-continue").forEach(function (btn) {
                btn.addEventListener("click", function () {
                    btn.disabled = true;
                    var waitingKind = btn.dataset.waitingKind || "";
                    var workflowId = btn.dataset.workflowId;
                    var runId = btn.dataset.runId;
                    function submitContinue(feedback) {
                        continueWorkflowRun(workflowId, runId, { input: feedback || "" })
                            .then(function (resp) {
                                snack(workflowFeedbackText(resp, "Run continued"));
                                loadActiveRuns();
                                if (currentWorkflowId) loadDetail(currentWorkflowId);
                            })
                            .catch(function (e) {
                                btn.disabled = false;
                                snack(workflowErrorText(e, "Failed to continue"), "error");
                            });
                    }
                    if (waitingKind === "ide_handoff") {
                        btn.disabled = false;
                        openIdeHandoffModal(submitContinue);
                        return;
                    }
                    submitContinue("");
                });
            });
            listEl.querySelectorAll(".wf-active-stop").forEach(function (btn) {
                btn.addEventListener("click", function () {
                    var url = btn.dataset.cancelUrl || "";
                    if (!url) return;
                    btn.disabled = true;
                    api("POST", url.replace(/^\/api/, ""))
                        .then(function () { snack("Execution cancelled"); loadActiveRuns(); })
                        .catch(function (e) { btn.disabled = false; snack(e.message || "Failed to cancel", "error"); });
                });
            });
            bindApprovalDecisionButtons(listEl);
        }).catch(function () {
            renderWorkflowTickets(workflowQueueTickets);
            return [];
        });
    }

    function renderWorkflowExecutionSessions(sessions) {
        var listEl = document.getElementById("wf-execution-sessions-list");
        var emptyEl = document.getElementById("wf-execution-sessions-empty");
        var clearBtn = document.getElementById("wf-clear-execution-sessions");
        if (!listEl || !emptyEl) return;
        sessions = Array.isArray(sessions) ? sessions : [];
        if (clearBtn) clearBtn.disabled = !sessions.length;
        if (!sessions.length) {
            listEl.innerHTML = "";
            emptyEl.classList.remove("hidden");
            return;
        }
        emptyEl.classList.add("hidden");
        listEl.innerHTML = sessions.map(function (session) {
            var active = executionSessionIsActive(session);
            var liveConnected = !!session.live_connected;
            var status = session.status || "session";
            var expanded = String(expandedWorkflowExecutionSessionId || "") === String(session.id || "");
            var timeLabel = active
                ? ("Elapsed " + formatElapsed(session.elapsed_seconds))
                : (session.duration_seconds != null ? ("Duration " + formatElapsed(session.duration_seconds)) : "");
            var eventCount = Array.isArray(session.events) ? session.events.length : 0;
            var latestEvent = eventCount ? session.events[eventCount - 1] : null;
            var output = executionSessionOutputText(session);
            var instruction = executionSessionInstructionPreview(session);
            var runtimeSnapshot = executionSessionRuntimeSnapshot(session);
            var runtimeUrls = runtimeSnapshot && Array.isArray(runtimeSnapshot.urls) ? runtimeSnapshot.urls : [];
            var runtimeUrl = runtimeUrls.length && runtimeUrls[0] && runtimeUrls[0].url ? runtimeUrls[0].url : "";
            var runtimeCount = runtimeSnapshot && runtimeSnapshot.active_terminal_count != null ? runtimeSnapshot.active_terminal_count : null;
            var started = session.started_at ? new Date(session.started_at).toLocaleString() : "";
            var completed = session.completed_at ? new Date(session.completed_at).toLocaleString() : "";
            var detailHtml = expanded ? (
                '<div class="mt-3 border-t border-white/10 pt-3 space-y-3">' +
                    '<div class="grid grid-cols-1 md:grid-cols-2 gap-2 text-xs">' +
                        '<div><span class="text-gray-500">Started:</span> <span class="text-gray-300">' + esc(started || "-") + '</span></div>' +
                        '<div><span class="text-gray-500">Completed:</span> <span class="text-gray-300">' + esc(completed || "-") + '</span></div>' +
                        '<div><span class="text-gray-500">Folder:</span> <span class="text-gray-300 font-mono break-all">' + esc(session.project_folder || "-") + '</span></div>' +
                        '<div><span class="text-gray-500">Session:</span> <span class="text-gray-300">#' + esc(session.id) + '</span></div>' +
                    '</div>' +
                    renderRuntimeSnapshot(runtimeSnapshot) +
                    (instruction ? '<div><p class="text-[11px] uppercase tracking-wide text-gray-500 mb-1">Instruction</p><pre class="max-h-40 overflow-auto whitespace-pre-wrap rounded bg-black/20 border border-white/10 p-2 text-[11px] text-gray-300">' + esc(instruction) + '</pre></div>' : '') +
                    (output ? '<div><p class="text-[11px] uppercase tracking-wide text-gray-500 mb-1">Output</p><pre class="max-h-48 overflow-auto whitespace-pre-wrap rounded bg-black/20 border border-white/10 p-2 text-[11px] text-gray-300">' + esc(output) + '</pre></div>' : '') +
                    '<div><p class="text-[11px] uppercase tracking-wide text-gray-500 mb-1">Events</p>' +
                        (eventCount ? '<div class="rounded border border-white/10 divide-y divide-white/10">' + session.events.slice(-8).map(function (event) {
                            return '<div class="px-2 py-1.5 text-xs">' +
                                '<div class="flex items-center gap-2">' +
                                    '<span class="text-gray-500">' + esc(event.created_at ? new Date(event.created_at).toLocaleTimeString() : "") + '</span>' +
                                    '<span class="text-gray-300">' + esc(event.event_type || "event") + '</span>' +
                                    (event.status ? '<span class="text-gray-500">/ ' + esc(event.status) + '</span>' : '') +
                                '</div>' +
                                (event.message ? '<div class="text-gray-400 mt-0.5 whitespace-pre-wrap">' + esc(event.message) + '</div>' : '') +
                            '</div>';
                        }).join("") + '</div>' : '<div class="text-xs text-gray-500">No events recorded yet.</div>') +
                    '</div>' +
                '</div>'
            ) : "";
            return '<div class="rounded border border-white/10 bg-[#152054]/45 px-3 py-2">' +
                '<div class="flex items-start gap-3">' +
                    '<div class="min-w-0 flex-1">' +
                        '<div class="flex items-center gap-2 min-w-0">' +
                            '<span class="text-xs text-gray-500">Session #' + esc(session.id) + '</span>' +
                            '<span class="text-[11px] px-1.5 py-0.5 rounded ' + executionSessionStatusClass(status) + '">' + esc(status) + '</span>' +
                            '<span class="text-[11px] px-1.5 py-0.5 rounded bg-white/10 text-gray-300">' + esc(session.backend_id || session.route_backend || "backend") + '</span>' +
                            '<span class="text-[11px] text-gray-500 truncate">' + esc(session.model || session.selected_model || "auto") + '</span>' +
                            (session.external_thread_id ? '<span class="text-[11px] text-gray-500 truncate">thread ' + esc(session.external_thread_id) + '</span>' : '') +
                            (timeLabel ? '<span class="ml-auto text-xs text-gray-500">' + esc(timeLabel) + '</span>' : '') +
                        '</div>' +
                        '<div class="mt-1 text-sm text-white truncate">' + esc(session.ticket_title || ("Ticket #" + (session.ticket_id || ""))) + '</div>' +
                        '<div class="mt-1 grid grid-cols-1 md:grid-cols-3 gap-1 text-xs">' +
                            '<div><span class="text-gray-500">Project:</span> <span class="text-gray-200">' + esc(session.project_name || (session.project_id ? "Project #" + session.project_id : "No project")) + '</span></div>' +
                            '<div><span class="text-gray-500">Board:</span> <span class="text-gray-200">' + esc(session.board_name || "No board") + '</span></div>' +
                            '<div><span class="text-gray-500">Runtime:</span> <span class="text-gray-200">' + esc(runtimeUrl || (runtimeCount != null ? runtimeCount + " terminal(s)" : "Not observed")) + '</span></div>' +
                        '</div>' +
                        (latestEvent ? '<div class="mt-2 text-xs text-gray-400 truncate">' + esc(latestEvent.message || latestEvent.event_type || "") + '</div>' : '') +
                        (session.error ? '<div class="mt-2 text-xs text-red-300 whitespace-pre-wrap">' + esc(session.error) + '</div>' : '') +
                        detailHtml +
                    '</div>' +
                    '<div class="flex flex-col items-end gap-1 flex-shrink-0">' +
                        '<button type="button" class="wf-execution-session-toggle px-2 py-1 rounded border border-white/20 text-gray-300 text-xs hover:bg-white/10" data-session-id="' + esc(session.id) + '">' + (expanded ? "Hide" : "Details") + '</button>' +
                        ((active || liveConnected) && session.project_id && (session.backend_id || session.route_backend) ? '<button type="button" class="wf-execution-session-disconnect px-2 py-1 rounded border border-red-500/40 text-red-200 text-xs hover:bg-red-500/10" data-project-id="' + esc(session.project_id) + '" data-backend-id="' + esc(session.backend_id || session.route_backend || "") + '" data-board-id="' + esc(session.board_id || "") + '">Disconnect</button>' : '') +
                        (session.ticket_id ? '<button type="button" class="wf-execution-session-ticket px-2 py-1 rounded border border-white/20 text-gray-300 text-xs hover:bg-white/10" data-ticket-id="' + esc(session.ticket_id) + '">Open ticket</button>' : '') +
                    '</div>' +
                '</div>' +
            '</div>';
        }).join("");
        listEl.querySelectorAll(".wf-execution-session-toggle").forEach(function (btn) {
            btn.addEventListener("click", function () {
                var id = btn.dataset.sessionId || "";
                expandedWorkflowExecutionSessionId = String(expandedWorkflowExecutionSessionId || "") === id ? null : id;
                renderWorkflowExecutionSessions(latestWorkflowExecutionSessions);
            });
        });
        listEl.querySelectorAll(".wf-execution-session-ticket").forEach(function (btn) {
            btn.addEventListener("click", function () {
                var ticketId = btn.dataset.ticketId || "";
                if (!ticketId) return;
                api("GET", "/tickets/tickets/" + encodeURIComponent(ticketId))
                    .then(function (ticket) {
                        openWorkflowTicketModal(ticket, { selected: { source: "database", value: "", label: ticket.board_name || "Workflow execution" } });
                    })
                    .catch(function (e) { snack(e.message || "Failed to open ticket", "error"); });
            });
        });
        listEl.querySelectorAll(".wf-execution-session-disconnect").forEach(function (btn) {
            btn.addEventListener("click", function () {
                var projectId = btn.dataset.projectId || "";
                var backendId = btn.dataset.backendId || "";
                var boardId = btn.dataset.boardId || "";
                if (!projectId || !backendId) return;
                api("POST", "/projects/" + encodeURIComponent(projectId) + "/cli-session/disconnect", {
                    backend_id: backendId,
                    board_id: boardId || null
                }).then(function (data) {
                    snack((data && data.message) || "Session disconnected", "success");
                    loadWorkflowExecutionSessions({ quiet: true });
                    if (
                        String(workflowBoardProjectId() || "") === String(projectId) &&
                        String(workflowCliActiveBackend() || "") === String(backendId) &&
                        String(((workflowCliAreaContext() || {}).board_id) || "") === String(boardId || "")
                    ) {
                        disconnectWorkflowCliWs();
                    }
                }).catch(function (e) {
                    snack(e.message || "Failed to disconnect session", "error");
                });
            });
        });
    }

    function loadWorkflowExecutionSessions(options) {
        options = options || {};
        if (!currentWorkflowId) {
            latestWorkflowExecutionSessions = [];
            renderWorkflowExecutionSessions([]);
            renderWorkflowCliSessionThread([]);
            stopExecutionSessionPolling();
            renderWorkflowTickets(workflowQueueTickets);
            refreshWorkflowCliTabIfVisible();
            return;
        }
        api("GET", "/tickets/workflows/" + encodeURIComponent(currentWorkflowId) + "/execution-sessions?limit=50")
            .then(function (data) {
                latestWorkflowExecutionSessions = Array.isArray(data.sessions) ? data.sessions : [];
                renderWorkflowExecutionSessions(latestWorkflowExecutionSessions);
                renderWorkflowCliSessionThread(latestWorkflowExecutionSessions);
                syncExecutionSessionPolling();
                renderWorkflowTickets(workflowQueueTickets);
                refreshWorkflowCliTabIfVisible();
            })
            .catch(function (e) {
                latestWorkflowExecutionSessions = [];
                renderWorkflowExecutionSessions([]);
                renderWorkflowCliSessionThread([]);
                syncExecutionSessionPolling();
                if (!options.quiet) snack(e.message || "Failed to load CLI execution sessions", "error");
            });
    }

    function loadWorkflowTicketQueue() {
        if (!currentWorkflowId) {
            workflowQueueTickets = [];
            renderWorkflowTickets([]);
            renderLoopRunTicketContext();
            return;
        }
        api("GET", "/tickets/workflows/" + encodeURIComponent(currentWorkflowId) + "/tickets")
            .then(function (tickets) {
                workflowQueueTickets = Array.isArray(tickets) ? tickets : [];
                rebuildWorkflowQueueExternalLinkIndex();
                renderWorkflowTickets(workflowQueueTickets);
                renderLoopRunTicketContext();
                refreshWorkflowBoardTicketsFromQueue();
            })
            .catch(function (e) {
                snack(e.message || "Failed to load workflow tickets", "error");
            });
    }

    function activeRunByTicketId(ticketId) {
        var id = String(ticketId || "");
        return (latestActiveRuns || []).filter(function (r) {
            return r && r.ticket_id && String(r.ticket_id) === id && currentWorkflowId && String(r.workflow_id) === String(currentWorkflowId);
        })[0] || null;
    }

    function getSelectedWorkflowBoardOption() {
        var select = document.getElementById("wf-board-select");
        if (!select || !select.value) return null;
        return (workflowBoardOptions || []).filter(function (opt) { return opt.value === select.value; })[0] || null;
    }

    function workflowTicketMatchesSelectedBoard(ticket, selected) {
        if (!ticket) return false;
        selected = selected || getSelectedWorkflowBoardOption();
        if (!selected) return true;
        var localBoardId = workflowBoardLocalId(selected);
        if (localBoardId && ticket.board_id != null && String(ticket.board_id) === String(localBoardId)) return true;
        if (selected.name && ticket.board_name && String(ticket.board_name).toLowerCase() === String(selected.name).toLowerCase()) return true;
        return false;
    }

    function workflowQueueTicketsForSelectedBoard(tickets) {
        tickets = Array.isArray(tickets) ? tickets : [];
        var selected = getSelectedWorkflowBoardOption();
        if (!selected) return tickets;
        return tickets.filter(function (ticket) { return workflowTicketMatchesSelectedBoard(ticket, selected); });
    }

    // Extracted to wf_route_cards.js (Route Cards, IDE/Harness Handoff Modal & Run Command Center)
    function openIdeHandoffModal() { return _wfRouteCards().openIdeHandoffModal.apply(null, arguments); }
    function openWorkflowHarnessModal() { return _wfRouteCards().openWorkflowHarnessModal.apply(null, arguments); }
    function renderBlueprintAdherencePanel() { return _wfRouteCards().renderBlueprintAdherencePanel.apply(null, arguments); }
    function renderRouteCard() { return _wfRouteCards().renderRouteCard.apply(null, arguments); }
    function renderRunCommandCenter() { return _wfRouteCards().renderRunCommandCenter.apply(null, arguments); }
    function syncWorkflowHarnessHandoffButton() { return _wfRouteCards().syncWorkflowHarnessHandoffButton.apply(null, arguments); }
    function workflowCleanStringList() { return _wfRouteCards().workflowCleanStringList.apply(null, arguments); }


    function workflowQueueTicketLocked(ticketId) {
        if (!ticketId) return false;
        return !!(activeRunByTicketId(ticketId) || activeExecutionSessionByTicketId(ticketId));
    }

    function workflowQueueTicketTitle(ticketId) {
        var ticket = workflowQueueTicketById(ticketId);
        return ticket ? (ticket.title || ("Ticket #" + ticket.id)) : ("Ticket #" + ticketId);
    }

    function copyWorkflowQueueTicket(ticketId) {
        var ticket = workflowQueueTicketById(ticketId);
        if (!ticket) {
            snack("Could not find ticket to copy", "error");
            return;
        }
        var ticketUi = ensureWorkflowTicketUi();
        if (ticketUi && typeof ticketUi.copyTicketToClipboard === "function") {
            ticketUi.copyTicketToClipboard(ticket);
            return;
        }
        if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
            snack("Clipboard is unavailable in this browser", "error");
            return;
        }
        var text = (ticket.title || "").trim();
        var description = stripHtml(ticket.description || "").trim();
        if (description) text += (text ? "\n\n" : "") + description;
        navigator.clipboard.writeText(text || "(empty ticket)")
            .then(function () { snack("Copied title and description", "success"); })
            .catch(function (e) { snack("Copy failed: " + (e && e.message ? e.message : String(e)), "error"); });
    }

    function sendWorkflowQueueTicketToOrchestrator(ticketId, btnEl) {
        var ticket = workflowQueueTicketById(ticketId);
        if (!ticket) {
            snack("Could not find ticket to send to orchestrator", "error");
            return;
        }
        if (btnEl) btnEl.disabled = true;
        startWorkflowTicketDiscussion(ticket, true);
        setTimeout(function () {
            if (btnEl) btnEl.disabled = false;
        }, 1000);
    }

    function syncWorkflowQueueSelectionUi() {
        document.querySelectorAll(".wf-workflow-ticket-row").forEach(function (row) {
            var selected = selectedWorkflowQueueTicketId &&
                String(row.dataset.ticketId) === String(selectedWorkflowQueueTicketId);
            row.classList.toggle("is-selected", !!selected);
            row.setAttribute("aria-selected", selected ? "true" : "false");
        });
        syncWorkflowQueueActionButtons();
        renderLoopRunTicketContext();
    }

    function syncWorkflowQueueActionButtons() {
        var runAll = document.getElementById("wf-run-all-btn");
        var queue = workflowQueueTicketsForSelectedBoard(workflowQueueTickets || []);
        var runnable = queue.filter(function (t) { return !activeRunByTicketId(t.id); });
        if (runAll) {
            runAll.disabled = !(currentWorkflowId && runnable.length && !workflowHasActiveRuns());
        }
    }

    function runAllWorkflowQueueTickets() {
        if (!currentWorkflowId || workflowHasActiveRuns()) {
            snack("A run is already active", "error");
            return;
        }
        var queue = workflowQueueTicketsForSelectedBoard(workflowQueueTickets || [])
            .filter(function (t) { return !activeRunByTicketId(t.id); });
        if (!queue.length) {
            snack("No runnable tickets in the queue", "error");
            return;
        }
        var first = queue[0];
        snack("Running queue (" + queue.length + " tickets). First: " + (first.title || ("#" + first.id)), "info");
        openWorkflowRunPreview(first.id, queue.map(function (ticket) { return String(ticket.id); }));
    }

    function filterRunsForSelectedTicket(runs) {
        if (!workflowRunsFilterTicketId) return runs;
        return (runs || []).filter(function (r) {
            return String(r.ticket_id) === String(workflowRunsFilterTicketId);
        });
    }

    function focusWorkflowRun(runId, options) {
        options = options || {};
        if (!runId || !currentWorkflowId) return;
        loopFeedRunId = runId;
        workflowMemoryRunId = runId;
        if (options.ticketId) workflowRunsFilterTicketId = String(options.ticketId);
        if (options.switchTab === "loop") switchTab("loop", { persist: true });
        else if (options.switchTab === "runs") {
            switchTab("runs", { persist: true });
            switchRunsSubtab("history");
        }
        syncLoopFeedRunSelect();
        loadLoopActivityFeed({ quiet: false });
        renderLoopRunTicketContext();
    }

    function workflowLoopHasSelectedTicket() {
        return !!selectedWorkflowQueueTicketId;
    }

    function syncWorkflowLoopTabAvailability() {
        var hasTicketContext = workflowLoopHasSelectedTicket();
        document.querySelectorAll('.wf-tab[data-tab="loop"]').forEach(function (btn) {
            btn.disabled = false;
            btn.classList.remove("opacity-50", "cursor-not-allowed");
            btn.title = hasTicketContext
                ? "Design this loop and view the selected ticket's activity"
                : "Design the workflow loop";
        });
    }

    function selectWorkflowQueueTicket(ticketId, rowEl) {
        selectedWorkflowQueueTicketId = ticketId ? String(ticketId) : null;
        workflowRunsFilterTicketId = selectedWorkflowQueueTicketId;
        if (!selectedWorkflowQueueTicketId) {
            loopFeedRunId = null;
            workflowMemoryRunId = null;
        }
        syncWorkflowQueueSelectionUi();
        syncWorkflowLoopTabAvailability();
        syncLoopFeedRunSelect();
        renderLoopRunTicketContext();
        if (rowEl && typeof rowEl.focus === "function") rowEl.focus();
    }

    function ensureWorkflowQueueSelection(tickets) {
        tickets = Array.isArray(tickets) ? tickets : [];
        var visibleTickets = workflowQueueTicketsForSelectedBoard(tickets);
        if (!visibleTickets.length) {
            selectWorkflowQueueTicket(null);
            return;
        }
        var stillVisible = selectedWorkflowQueueTicketId && visibleTickets.some(function (ticket) {
            return String(ticket.id) === String(selectedWorkflowQueueTicketId);
        });
        if (!stillVisible) {
            // On refresh/reconnect, recover the ticket that is actually running
            // before falling back to the first queue row. Otherwise Mission
            // Control can label one ticket while showing another ticket's run.
            var activeRun = currentWorkflowActiveRun();
            var activeTicket = activeRun && activeRun.ticket_id && visibleTickets.filter(function (ticket) {
                return String(ticket.id) === String(activeRun.ticket_id);
            })[0];
            selectWorkflowQueueTicket(String(activeTicket ? activeTicket.id : visibleTickets[0].id));
            return;
        }
        syncWorkflowQueueSelectionUi();
    }

    function isWorkflowQueueKeyboardContext() {
        var ticketsTab = document.getElementById("wf-tab-tickets");
        if (!ticketsTab || ticketsTab.classList.contains("hidden")) return false;
        var modal = document.getElementById("kb-ticket-modal");
        if (modal && !modal.classList.contains("hidden")) return false;
        var confirmModal = document.getElementById("decisions-confirm-modal");
        if (confirmModal) return false;
        return true;
    }

    function removeWorkflowQueueTicket(ticketId, options) {
        options = options || {};
        if (!ticketId || !currentWorkflowId) return;
        if (workflowQueueTicketLocked(ticketId)) {
            snack("Cannot remove a ticket while it is running", "error");
            return;
        }
        var title = workflowQueueTicketTitle(ticketId);
        function performRemove() {
            var removedTicket = workflowQueueTicketById(ticketId);
            var externalKey = workflowExternalLinkKeyFromTicketRecord(removedTicket);
            api("DELETE", "/tickets/workflows/" + encodeURIComponent(currentWorkflowId) + "/tickets/" + encodeURIComponent(ticketId))
                .then(function () {
                    snack("Ticket removed from workflow queue");
                    workflowQueueTickets = workflowQueueTickets.filter(function (item) {
                        return String(item.id) !== String(ticketId);
                    });
                    if (selectedWorkflowQueueTicketId && String(selectedWorkflowQueueTicketId) === String(ticketId)) {
                        selectedWorkflowQueueTicketId = null;
                    }
                    renderWorkflowTickets(workflowQueueTickets);
                    restoreWorkflowBoardTicketAfterQueueRemove(ticketId, externalKey);
                })
                .catch(function (e) { snack(e.message || "Failed to remove ticket", "error"); });
        }
        if (options.skipConfirm) {
            performRemove();
            return;
        }
        showConfirmModal({
            title: "Remove from workflow",
            message: 'Remove "' + title + '" from this workflow queue?\n\nThe ticket stays on its board but is no longer linked to this workflow.',
            confirmLabel: "Remove",
            onConfirm: performRemove
        });
    }

    function createWorkflowQueueListRow(ticket, queueId, options) {
        options = options || {};
        var run = activeRunByTicketId(ticket.id);
        var executionSession = activeExecutionSessionByTicketId(ticket.id);
        var locked = !!(run || executionSession);
        var loopLocked = workflowHasActiveRuns();
        var canReorder = !options.static && !locked && !loopLocked;
        var status = run ? (run.status || "running") : (executionSession ? (executionSession.status || "running") : (ticket.workflow_status || "queued"));
        var statusLabel = status ? status.charAt(0).toUpperCase() + status.slice(1) : "Queued";
        var timeLabel = workflowQueueTicketTimeLabel(ticket);
        var timeLive = workflowQueueTicketTimeIsLive(ticket);
        var elapsedSeconds = workflowQueueTicketDisplaySeconds(ticket);
        var showTime = timeLive || elapsedSeconds > 0;
        var timeClass = timeLive
            ? "bg-sky-500/20 text-sky-200"
            : "bg-white/10 text-gray-300";
        var title = ticket.title || ("Ticket #" + ticket.id);
        var cleanDesc = stripHtml(ticket.description || "").replace(/\s+/g, " ").trim();
        var badgeOpts = { interactive: true, ticketId: ticket.id, locked: locked || loopLocked };
        var descHtml = cleanDesc
            ? '<div class="kb-ticket-list-desc" tabindex="0" title="' + esc(cleanDesc) + '"><div class="kb-ticket-list-desc-track"><span>' + esc(cleanDesc) + "</span></div></div>"
            : "";
        var contentClass = "kb-ticket-list-content" + (cleanDesc ? "" : " kb-ticket-list-content--no-desc");
        var titleHtml = '<div class="kb-ticket-list-title-wrap" title="' + esc(title) + '">' + esc(title) + "</div>";
        var row = document.createElement("div");
        row.className = "kb-ticket-list-row wf-workflow-ticket-row" + (run ? " wf-workflow-ticket-row--running" : "");
        if (options.static) row.className += " wf-workflow-ticket-row--static";
        row.dataset.ticketId = String(ticket.id);
        row.tabIndex = 0;
        row.setAttribute("role", "option");
        row.setAttribute("aria-selected", selectedWorkflowQueueTicketId && String(selectedWorkflowQueueTicketId) === String(ticket.id) ? "true" : "false");
        if (selectedWorkflowQueueTicketId && String(selectedWorkflowQueueTicketId) === String(ticket.id)) {
            row.classList.add("is-selected");
        }
        row.innerHTML =
            '<div class="kb-ticket-list-prefix">' +
                workflowListDragHandleHtml(canReorder, options.static ? "Selected ticket" : (loopLocked ? "Loop is running — reorder locked" : "Drag to reorder queue")) +
                '<span class="kb-ticket-list-badges wf-workflow-queue-badges">' +
                    (options.static ? "" : '<span class="wf-queue-position-label" title="Queue position">' + esc(String(queueId) + ".") + "</span>") +
                    workflowPriorityBadgeHtml(ticket.priority, badgeOpts) +
                    workflowComplexityBadgeHtml(ticket.complexity, badgeOpts) +
                "</span>" +
            "</div>" +
            '<div class="' + contentClass + '">' +
                titleHtml +
                descHtml +
            "</div>" +
            '<div class="kb-ticket-list-actions wf-workflow-queue-actions">' +
                '<span class="wf-ticket-status-time inline-flex h-6 items-center justify-center whitespace-nowrap text-[9px] px-1 rounded tabular-nums leading-none ' + executionSessionStatusClass(status) + '" title="Workflow status' + (showTime ? " and time spent" : "") + '">' +
                    '<span class="wf-ticket-status-label">' + esc(statusLabel) + "</span>" +
                    (showTime
                        ? '<span class="wf-ticket-status-time-divider" aria-hidden="true">·</span><span class="wf-ticket-time-display ' + timeClass + '" data-ticket-id="' + esc(ticket.id) + '">' + esc(timeLabel) + "</span>"
                        : "") +
                "</span>" +
                '<button type="button" class="wf-workflow-ticket-copy kb-card-action-btn kb-act-copy" data-ticket-id="' + esc(ticket.id) + '" title="Copy title and description" aria-label="Copy title and description">' +
                    '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 01-2-2V4a2 2 0 012-2h9a2 2 0 012 2v1"/></svg>' +
                "</button>" +
                '<button type="button" class="wf-workflow-ticket-orchestrator kb-card-action-btn kb-act-agent" data-ticket-id="' + esc(ticket.id) + '" title="Send to Orchestrator" aria-label="Send to Orchestrator">' +
                    '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2v4"/><path d="M12 18v4"/><rect x="4" y="6" width="16" height="12" rx="3"/><circle cx="9" cy="12" r="1"/><circle cx="15" cy="12" r="1"/><path d="M9 15h6"/></svg>' +
                "</button>" +
                '<button type="button" class="wf-workflow-ticket-loop kb-card-action-btn kb-act-loop" data-ticket-id="' + esc(ticket.id) + '" title="Open this ticket in the loop tab" aria-label="Open ticket loop">' + SVG_LOOP + "</button>" +
                (!run ? '<button type="button" class="wf-workflow-ticket-run kb-card-action-btn kb-act-play" data-ticket-id="' + esc(ticket.id) + '" title="Run ticket through this workflow" aria-label="Run ticket">' + SVG_PLAY + "</button>" : "") +
                (locked ? "" : '<button type="button" class="wf-workflow-ticket-remove kb-card-action-btn kb-act-delete" data-ticket-id="' + esc(ticket.id) + '" title="Remove from workflow" aria-label="Remove from workflow">' + SVG_TRASH + "</button>") +
            "</div>";
        if (canReorder) {
            attachWorkflowQueueTicketDrag(row);
        }
        return row;
    }

    function initWorkflowQueueDescMarquees(rootEl) {
        (rootEl || document).querySelectorAll(".wf-workflow-queue-list .kb-ticket-list-desc").forEach(function (container) {
            if (!container || container.dataset.marqueeInit === "done") return;
            var track = container.querySelector(".kb-ticket-list-desc-track");
            if (!track) {
                container.dataset.marqueeInit = "done";
                return;
            }
            var first = track.querySelector("span");
            if (!first) return;
            var text = (first.textContent || "").trim();
            if (!text) {
                container.dataset.marqueeInit = "done";
                return;
            }
            requestAnimationFrame(function () {
                if (container.dataset.marqueeInit === "done") return;
                if (track.scrollWidth <= container.clientWidth + 1) {
                    container.dataset.marqueeInit = "done";
                    return;
                }
                container.dataset.marqueeInit = "done";
                container.classList.add("kb-ticket-list-desc--marquee");
                var clone = first.cloneNode(true);
                clone.setAttribute("aria-hidden", "true");
                track.appendChild(clone);
                var duration = Math.max(10, Math.round(track.scrollWidth / 40));
                track.style.setProperty("--kb-marquee-duration", duration + "s");
            });
        });
    }

    function renderWorkflowTickets(tickets) {
        var listEl = document.getElementById("wf-workflow-tickets-list");
        var emptyEl = document.getElementById("wf-workflow-tickets-empty");
        if (!listEl || !emptyEl) return;
        tickets = Array.isArray(tickets) ? tickets.slice() : [];
        tickets.sort(function (a, b) {
            return (a.workflow_queue_position || 0) - (b.workflow_queue_position || 0) || (a.id || 0) - (b.id || 0);
        });
        if (!tickets.length) {
            listEl.innerHTML = '<div class="wf-workflow-drop-hint h-full min-h-[300px] flex items-center justify-center text-center text-sm text-gray-500 pointer-events-none" data-hint-default="Drop a ticket here to add it to this workflow queue." data-hint-drop="Drop here">Drop a ticket here to add it to this workflow queue.</div>';
            emptyEl.classList.remove("hidden");
            listEl.classList.add("border-dashed");
            selectWorkflowQueueTicket(null);
            bindWorkflowTicketDropZone();
            renderWorkflowBoardTimeTotal();
            refreshWorkflowCliTabIfVisible();
            return;
        }
        var visibleTickets = workflowQueueTicketsForSelectedBoard(tickets);
        if (!visibleTickets.length) {
            listEl.innerHTML = '<div class="wf-workflow-drop-hint h-full min-h-[300px] flex items-center justify-center text-center text-sm text-gray-500 pointer-events-none" data-hint-default="No tickets from this board are in the workflow queue. Drop a ticket from the board list to add one." data-hint-drop="Drop here">No tickets from this board are in the workflow queue. Drop a ticket from the board list to add one.</div>';
            emptyEl.classList.remove("hidden");
            listEl.classList.add("border-dashed");
            selectWorkflowQueueTicket(null);
            bindWorkflowTicketDropZone();
            renderWorkflowBoardTimeTotal();
            refreshWorkflowCliTabIfVisible();
            return;
        }
        emptyEl.classList.add("hidden");
        listEl.classList.remove("border-dashed");
        var listWrap = document.createElement("div");
        listWrap.className = "wf-workflow-queue-list space-y-1";
        visibleTickets.forEach(function (ticket, idx) {
            listWrap.appendChild(createWorkflowQueueListRow(ticket, idx + 1));
        });
        listEl.innerHTML = "";
        listEl.appendChild(listWrap);
        bindWorkflowTicketQueueRows(listEl);
        bindWorkflowQueueMetricBadges(listEl);
        bindWorkflowTicketDropZone();
        ensureWorkflowQueueSelection(tickets);
        requestAnimationFrame(function () {
            initWorkflowQueueDescMarquees(listWrap);
            ensureWorkflowTicketTimerTick();
        });
        renderWorkflowBoardTimeTotal();
        refreshWorkflowCliTabIfVisible();
    }

    function openWorkflowTicketLoop(ticketId, rowEl) {
        if (!ticketId) return;
        selectWorkflowQueueTicket(ticketId, rowEl || null);
        var run = activeRunByTicketId(ticketId) || runRecordById(loopFeedRunId);
        if (run && String(run.ticket_id || "") === String(ticketId)) {
            focusWorkflowRun(run.id, { ticketId: ticketId, switchTab: "loop" });
            return;
        }
        switchTab("loop", { persist: true });
        renderLoopRunTicketContext();
    }

    function normalizeComplexity(value) {
        value = String(value || "medium").toLowerCase();
        return value === "low" || value === "high" ? value : "medium";
    }

    function refreshWorkflowQueueTicketMetricBadge(ticketId, metric) {
        var ticket = workflowQueueTickets.filter(function (item) { return String(item.id) === String(ticketId); })[0];
        if (!ticket) return;
        var row = document.querySelector('.wf-workflow-ticket-row[data-ticket-id="' + ticketId + '"]');
        if (!row) return;
        var badge = row.querySelector('.wf-queue-metric-badge[data-metric="' + metric + '"]');
        if (!badge) return;
        var locked = !!(activeRunByTicketId(ticket.id) || activeExecutionSessionByTicketId(ticket.id));
        var html = metric === "priority"
            ? workflowPriorityBadgeHtml(ticket.priority, { interactive: true, ticketId: ticket.id, locked: locked })
            : workflowComplexityBadgeHtml(ticket.complexity, { interactive: true, ticketId: ticket.id, locked: locked });
        var wrap = document.createElement("div");
        wrap.innerHTML = html;
        var nextBadge = wrap.firstChild;
        if (!nextBadge) return;
        badge.replaceWith(nextBadge);
        bindWorkflowQueueMetricBadges(row);
    }

    function workflowBoardListBadgesHtml(ticket) {
        return workflowComplexityBadgeHtml(ticket.complexity, {}) + workflowPriorityBadgeHtml(ticket.priority, {});
    }

    function updateWorkflowBoardRenderStateTicket(ticketId, patch) {
        var state = workflowBoardRenderState;
        if (!state || !state.data || !Array.isArray(state.data.lanes)) return;
        state.data.lanes.forEach(function (lane) {
            (lane.tickets || []).forEach(function (ticket) {
                if (String(ticket.id) !== String(ticketId)) return;
                Object.keys(patch || {}).forEach(function (field) {
                    ticket[field] = patch[field];
                });
            });
        });
    }

    function reorderWorkflowBoardTicketRow(ticketKey) {
        var row = workflowBoardTicketRowForKey(ticketKey);
        if (!row) return;
        var body = row.closest(".kb-ticket-list-section-body");
        if (!body) return;
        var rows = Array.prototype.slice.call(body.querySelectorAll(".wf-board-ticket-row"));
        if (rows.length < 2) return;
        var entries = rows.map(function (entryRow) {
            var key = entryRow.dataset.ticketKey || "";
            var item = workflowBoardTicketByKey[key];
            return { key: key, row: entryRow, ticket: item && item.ticket };
        }).filter(function (entry) { return entry.ticket; });
        entries.sort(function (a, b) { return workflowBoardExecutionOrderCompare(a.ticket, b.ticket); });
        entries.forEach(function (entry) { body.appendChild(entry.row); });
    }

    function syncWorkflowBoardTicketView(ticketId, patch) {
        patch = patch || {};
        var fields = Object.keys(patch);
        if (!fields.length) return;
        var reorderKeys = {};
        Object.keys(workflowBoardTicketByKey || {}).forEach(function (ticketKey) {
            var item = workflowBoardTicketByKey[ticketKey];
            if (!item || !item.ticket || String(item.ticket.id) !== String(ticketId)) return;
            fields.forEach(function (field) {
                item.ticket[field] = patch[field];
            });
            var row = workflowBoardTicketRowForKey(ticketKey);
            if (!row) return;
            if (patch.title != null) {
                var titleEl = row.querySelector(".kb-ticket-list-title");
                if (titleEl) titleEl.textContent = patch.title || "";
            }
            if (patch.priority != null || patch.complexity != null) {
                var badges = row.querySelector(".kb-ticket-list-badges");
                if (badges) badges.innerHTML = workflowBoardListBadgesHtml(item.ticket);
            }
            if (patch.priority != null || patch.complexity != null) {
                reorderKeys[ticketKey] = true;
            }
        });
        updateWorkflowBoardRenderStateTicket(ticketId, patch);
        Object.keys(reorderKeys).forEach(function (ticketKey) {
            reorderWorkflowBoardTicketRow(ticketKey);
        });
    }

    function syncWorkflowQueueTicketView(ticketId, patch) {
        var ticket = workflowQueueTickets.filter(function (item) { return String(item.id) === String(ticketId); })[0];
        if (!ticket) return false;
        Object.keys(patch || {}).forEach(function (field) {
            ticket[field] = patch[field];
        });
        if (patch.priority != null) refreshWorkflowQueueTicketMetricBadge(ticketId, "priority");
        if (patch.complexity != null) refreshWorkflowQueueTicketMetricBadge(ticketId, "complexity");
        if (patch.title != null) {
            var row = document.querySelector('.wf-workflow-ticket-row[data-ticket-id="' + ticketId + '"]');
            if (row) {
                var titleEl = row.querySelector(".kb-ticket-list-title");
                if (titleEl) titleEl.textContent = patch.title || "";
            }
        }
        return true;
    }

    function closeWorkflowQueueMetricMenu() {
        if (wfQueueMetricMenuEl) wfQueueMetricMenuEl.classList.add("hidden");
        wfQueueMetricMenuState = null;
    }

    function workflowQueueMetricMenuOptions(metric) {
        if (metric === "priority") {
            return ["low", "medium", "high", "critical"].map(function (value) {
                return { value: value, label: value };
            });
        }
        return ["low", "medium", "high"].map(function (value) {
            return { value: value, label: workflowComplexityNumeral(value) };
        });
    }

    function ensureWorkflowQueueMetricMenu() {
        if (wfQueueMetricMenuEl) return wfQueueMetricMenuEl;
        var html = '<div id="wf-queue-metric-menu" class="hidden fixed z-[10000] min-w-[132px] bg-[#1a1f3a] border border-white/20 rounded-lg shadow-2xl py-1" role="menu"></div>';
        document.body.insertAdjacentHTML("beforeend", html);
        wfQueueMetricMenuEl = document.getElementById("wf-queue-metric-menu");
        wfQueueMetricMenuEl.addEventListener("click", function (evt) { evt.stopPropagation(); });
        return wfQueueMetricMenuEl;
    }

    function openWorkflowQueueMetricMenu(badge, evt) {
        if (!badge) return;
        var ticketId = badge.dataset.ticketId || "";
        var metric = badge.dataset.metric || "";
        if (!ticketId || !metric) return;
        var ticket = workflowQueueTickets.filter(function (item) { return String(item.id) === String(ticketId); })[0];
        if (!ticket) return;
        if (activeRunByTicketId(ticket.id) || activeExecutionSessionByTicketId(ticket.id)) return;

        var menu = ensureWorkflowQueueMetricMenu();
        var currentValue = metric === "priority"
            ? normalizeWorkflowPriority(ticket.priority)
            : normalizeComplexity(ticket.complexity);
        var title = metric === "priority" ? "Priority" : "Complexity";
        var options = workflowQueueMetricMenuOptions(metric);
        menu.innerHTML = '<div class="px-3 py-1.5 text-[10px] uppercase tracking-wide text-gray-500">' + esc(title) + "</div>" +
            options.map(function (option) {
                var active = option.value === currentValue;
                var itemClass = metric === "priority"
                    ? "kb-pri-" + option.value
                    : "kb-cx-" + option.value;
                return '<button type="button" class="wf-queue-metric-menu-item w-full text-left px-3 py-2 text-sm text-gray-200 hover:bg-white/10' + (active ? " is-active" : "") + '" role="menuitemradio" aria-checked="' + (active ? "true" : "false") + '" data-value="' + esc(option.value) + '">' +
                    '<span class="wf-queue-metric-menu-badge kb-metric-badge ' + itemClass + '">' + esc(option.label) + "</span>" +
                    (active ? '<span class="wf-queue-metric-menu-check" aria-hidden="true">✓</span>' : "") +
                "</button>";
            }).join("");
        menu.querySelectorAll(".wf-queue-metric-menu-item").forEach(function (btn) {
            btn.addEventListener("click", function (clickEvt) {
                clickEvt.preventDefault();
                clickEvt.stopPropagation();
                var value = btn.dataset.value || "";
                closeWorkflowQueueMetricMenu();
                updateWorkflowQueueTicketMetric(ticketId, metric, value);
            });
        });

        wfQueueMetricMenuState = { ticketId: ticketId, metric: metric };
        menu.classList.remove("hidden");
        var rect = badge.getBoundingClientRect();
        var left = rect.left;
        var top = rect.bottom + 4;
        menu.style.left = left + "px";
        menu.style.top = top + "px";
        var menuRect = menu.getBoundingClientRect();
        if (menuRect.right > window.innerWidth - 8) left = Math.max(8, window.innerWidth - menuRect.width - 8);
        if (menuRect.bottom > window.innerHeight - 8) top = Math.max(8, rect.top - menuRect.height - 4);
        menu.style.left = left + "px";
        menu.style.top = top + "px";
    }

    function updateWorkflowQueueTicketMetric(ticketId, metric, value) {
        var ticket = workflowQueueTickets.filter(function (item) { return String(item.id) === String(ticketId); })[0];
        if (!ticket || !ticket.id) return;
        var payload = {};
        var next;
        if (metric === "priority") {
            next = normalizeWorkflowPriority(value);
            if (normalizeWorkflowPriority(ticket.priority) === next) return;
            payload.priority = next;
        } else {
            next = normalizeComplexity(value);
            if (normalizeComplexity(ticket.complexity) === next) return;
            payload.complexity = next;
        }
        api("PUT", "/tickets/tickets/" + encodeURIComponent(ticket.id), payload)
            .then(function () {
                var patch = metric === "priority" ? { priority: next } : { complexity: next };
                if (metric === "priority") ticket.priority = next;
                else ticket.complexity = next;
                refreshWorkflowQueueTicketMetricBadge(ticket.id, metric);
                syncWorkflowBoardTicketView(ticket.id, patch);
            })
            .catch(function (e) {
                snack(e.message || ("Failed to update ticket " + metric), "error");
                renderWorkflowTickets(workflowQueueTickets);
            });
    }

    function bindWorkflowQueueMetricBadges(root) {
        (root || document).querySelectorAll(".wf-queue-metric-badge").forEach(function (badge) {
            if (badge.dataset.metricBound === "1") return;
            badge.dataset.metricBound = "1";
            badge.addEventListener("click", function (evt) {
                evt.preventDefault();
                evt.stopPropagation();
                if (wfQueueMetricMenuState &&
                    wfQueueMetricMenuState.ticketId === (badge.dataset.ticketId || "") &&
                    wfQueueMetricMenuState.metric === (badge.dataset.metric || "")) {
                    closeWorkflowQueueMetricMenu();
                    return;
                }
                openWorkflowQueueMetricMenu(badge, evt);
            });
        });
    }

    // Extracted to wf_run_preview.js (Workflow Run Preview Modal)
    function closeWorkflowRunPreview() { return _wfRunPreview().closeWorkflowRunPreview.apply(null, arguments); }
    function confirmWorkflowRunPreview() { return _wfRunPreview().confirmWorkflowRunPreview.apply(null, arguments); }
    function openWorkflowRunPreview() { return _wfRunPreview().openWorkflowRunPreview.apply(null, arguments); }
    function workflowCliTicketById() { return _wfRunPreview().workflowCliTicketById.apply(null, arguments); }


    function activeWorkflowDetailTab() {
        var active = document.querySelector(".wf-tab.active[data-tab]");
        return active ? (active.dataset.tab || "") : "";
    }

    function markWorkflowTicketGroupPending(ticketIds, pending) {
        ticketIds.forEach(function (ticketId) {
            var key = String(ticketId);
            if (pending) workflowTicketPendingRunStartedAt[key] = Date.now();
            else delete workflowTicketPendingRunStartedAt[key];
        });
    }

    function refreshWorkflowTicketGroupSurfaces() {
        loadWorkflowExecutionSessions();
        loadLoopActivityFeed({ quiet: true });
        loadOrchestratorTimeline({ quiet: true });
    }

    function handleWorkflowTicketGroupStarted(ticketIds, data) {
        var startedTicketIds = (data.started || []).map(function (item) { return String(item.ticket_id); });
        markWorkflowTicketGroupPending(ticketIds.filter(function (ticketId) {
            return startedTicketIds.indexOf(String(ticketId)) === -1;
        }), false);
        tickWorkflowTicketTimers();
        snack(workflowFeedbackText(data, "Ticket group started"));
        var activeTab = activeWorkflowDetailTab();
        if (!activeTab || activeTab === "tickets") switchTab("loop", { persist: false });
        return Promise.all([loadDetail(currentWorkflowId), loadWorkflowTicketQueue(), loadActiveRuns()]);
    }

    function handleWorkflowTicketGroupFailed(ticketIds, error) {
        markWorkflowTicketGroupPending(ticketIds, false);
        tickWorkflowTicketTimers();
        snack(workflowErrorText(error, "Failed to start ticket group"), "error");
    }

    function showWorkflowRunsTab() {
        workflowRunsSeenByWorkflowId[String(currentWorkflowId)] = true;
        var runsTabBtn = document.getElementById("wf-runs-tab-btn");
        if (runsTabBtn) runsTabBtn.classList.remove("hidden");
    }

    function workflowTicketGroupCanStart(ticketIds) {
        return Boolean(currentWorkflowId && ticketIds.length);
    }

    function startWorkflowTicketGroup(ticketIds) {
        ticketIds = (ticketIds || []).map(function (id) { return parseInt(id, 10); }).filter(Boolean);
        if (!workflowTicketGroupCanStart(ticketIds)) return;
        markWorkflowTicketGroupPending(ticketIds, true);
        ensureWorkflowTicketTimerTick();
        showWorkflowRunsTab();
        startPolling();
        api("POST", "/workflows/" + encodeURIComponent(currentWorkflowId) + "/run-ticket-group", {
            ticket_ids: ticketIds
        }).then(function (data) {
            return handleWorkflowTicketGroupStarted(ticketIds, data);
        }).then(function () {
            refreshWorkflowTicketGroupSurfaces();
        }).catch(function (e) {
            handleWorkflowTicketGroupFailed(ticketIds, e);
        });
    }

    function startWorkflowTicketRun(ticketId) {
        if (!currentWorkflowId || !ticketId) return;
        var ticket = workflowCliTicketById(ticketId) || workflowQueueTickets.filter(function (item) {
            return String(item.id) === String(ticketId);
        })[0];
        if (activeRunByTicketId(ticketId)) {
            snack("This ticket already has an active workflow run", "error");
            return;
        }
        workflowTicketPendingRunStartedAt[String(ticketId)] = Date.now();
        ensureWorkflowTicketTimerTick();
        var buttons = document.querySelectorAll('.wf-workflow-ticket-run[data-ticket-id="' + esc(ticketId) + '"]');
        buttons.forEach(function (btn) { btn.disabled = true; btn.textContent = "Starting"; });
        var runsTabBtn = document.getElementById("wf-runs-tab-btn");
        workflowRunsSeenByWorkflowId[String(currentWorkflowId)] = true;
        if (runsTabBtn) runsTabBtn.classList.remove("hidden");
        startPolling();
        [300, 1200, 2500].forEach(function (delay) {
            setTimeout(function () {
                loadActiveRuns();
                loadLoopActivityFeed({ quiet: true });
                loadOrchestratorTimeline({ quiet: true });
            }, delay);
        });
        api("POST", "/tickets/tickets/" + encodeURIComponent(ticketId) + "/send-to-workflow", {
            workflow_id: parseInt(currentWorkflowId, 10)
        }).then(function (data) {
            snack(workflowFeedbackText(data, "Ticket run started"));
            if (!activeWorkflowDetailTab() || activeWorkflowDetailTab() === "tickets") {
                switchTab("loop", { persist: false });
            }
            loadDetail(currentWorkflowId);
            loadWorkflowTicketQueue();
            loadActiveRuns().then(function () {
                if (data && data.run_id) {
                    focusWorkflowRun(data.run_id, {
                        ticketId: ticketId,
                        switchTab: activeWorkflowDetailTab() === "loop" ? "loop" : null
                    });
                } else {
                    renderLoopRunTicketContext();
                }
            });
            loadWorkflowExecutionSessions();
            loadLoopActivityFeed({ quiet: true });
        }).catch(function (e) {
            delete workflowTicketPendingRunStartedAt[String(ticketId)];
            tickWorkflowTicketTimers();
            snack(workflowErrorText(e, "Failed to start ticket run"), "error");
            buttons.forEach(function (btn) { btn.disabled = false; btn.textContent = "Run"; });
        });
    }

    function assignTicketToCurrentWorkflow(ticketId, payload, options) {
        options = options || {};
        if (!currentWorkflowId || !ticketId) return Promise.resolve({ status: "skipped" });
        var alreadyQueued = workflowQueueTickets.some(function (ticket) { return String(ticket.id) === String(ticketId); });
        if (alreadyQueued) {
            if (!options.silent) snack("Ticket is already in this workflow queue");
            return Promise.resolve({ status: "skipped" });
        }
        var linkKey = "database:" + String(ticketId);
        if (workflowPendingTicketLinks[linkKey]) {
            if (!options.silent) snack("Ticket is already being linked");
            return Promise.resolve({ status: "skipped" });
        }
        workflowPendingTicketLinks[linkKey] = true;
        markWorkflowBoardTicketPending(payload);
        return api("PUT", "/tickets/tickets/" + encodeURIComponent(ticketId), {
            linked_workflow_id: parseInt(currentWorkflowId, 10),
            workflow_queue_position: workflowQueueTickets.length
        }).then(function (result) {
            delete workflowPendingTicketLinks[linkKey];
            var queueTicketId = result && result.id ? result.id : ticketId;
            rememberWorkflowBoardTicketSource(queueTicketId, payload);
            if (!options.silent) snack("Ticket added to workflow queue");
            if (payload && payload.ticket_key) applyWorkflowBoardTicketLinkedState(payload.ticket_key, payload);
            return fetchWorkflowQueueTicketRecord(queueTicketId);
        }).then(function (ticket) {
            if (ticket) appendWorkflowQueueTicket(ticket);
            loadActiveRuns();
            return { status: "added" };
        }).catch(function (e) {
            if (!options.silent) snack(e.message || "Failed to add ticket to workflow", "error");
            delete workflowPendingTicketLinks[linkKey];
            return { status: "failed" };
        });
    }

    function copyExternalTicketToCurrentWorkflow(payload, options) {
        options = options || {};
        if (!currentWorkflowId || !payload) return Promise.resolve({ status: "skipped" });
        var destinationBoard = payload.destination_board_id
            ? null
            : workflowDatabaseBoardForProject(payload.default_project_id);
        var boardId = payload.destination_board_id || (destinationBoard && destinationBoard.id) || payload.local_board_id || payload.board_id;
        if (!boardId) {
            if (!options.silent) snack("Link this Jira/Trello board's project to a local board before adding tickets to a workflow", "error");
            return Promise.resolve({ status: "failed" });
        }
        var linkKey = workflowPayloadLinkKey(payload);
        if (linkKey && (workflowPendingTicketLinks[linkKey] || workflowLinkedExternalTicketKeys[linkKey])) {
            if (!options.silent) snack("Ticket is already linked to a workflow");
            return Promise.resolve({ status: "skipped" });
        }
        if (linkKey) workflowPendingTicketLinks[linkKey] = true;
        markWorkflowBoardTicketPending(payload);
        return api("POST", "/tickets/tickets/copy-external-to-board", {
            board_id: parseInt(boardId, 10),
            title: payload.title || "Untitled ticket",
            description: payload.description || "",
            priority: payload.priority || "medium",
            complexity: payload.complexity || "",
            external_source: payload.source || payload.external_source || "",
            external_id: payload.external_id || payload.ticket_id || "",
            external_url: payload.external_url || payload.url || "",
            media: Array.isArray(payload.media) ? payload.media : [],
            linked_project_id: payload.default_project_id || null,
            linked_workflow_id: parseInt(currentWorkflowId, 10)
        }).then(function (result) {
            if (linkKey) delete workflowPendingTicketLinks[linkKey];
            var newId = result && result.id;
            rememberWorkflowBoardTicketSource(newId, payload);
            if (!options.silent) snack("Ticket copied into workflow queue");
            if (payload && payload.ticket_key) applyWorkflowBoardTicketLinkedState(payload.ticket_key, payload);
            if (!newId) return { status: "failed" };
            return fetchWorkflowQueueTicketRecord(newId);
        }).then(function (ticket) {
            if (!ticket || ticket.status) return ticket;
            appendWorkflowQueueTicket(ticket);
            loadActiveRuns();
            return { status: "added" };
        }).catch(function (e) {
            if (!options.silent) snack(e.message || "Failed to copy ticket into workflow", "error");
            if (linkKey) delete workflowPendingTicketLinks[linkKey];
            return { status: "failed" };
        });
    }

    function addAllBoardTicketsToWorkflow(laneId) {
        if (!currentWorkflowId) {
            snack("Select a workflow first", "error");
            return;
        }
        var selected = getSelectedWorkflowBoardOption();
        if (!selected || !selected.default_project_id) {
            snack("Click the gear icon next to the board dropdown to link this board to a project", "error");
            return;
        }
        var items = getAddableBoardTicketItems(laneId);
        if (!items.length) {
            snack("No tickets available to add to this workflow");
            return;
        }
        var buttons = document.querySelectorAll(".wf-lane-add-all-board-tickets");
        buttons.forEach(function (btn) { btn.disabled = true; });
        var added = 0;
        var failed = 0;

        function finish() {
            refreshWorkflowLaneAddAllButtons();
            if (failed && !added) {
                snack("Failed to add tickets to workflow queue", "error");
                return;
            }
            if (!added) {
                snack("No tickets were added to this workflow");
                return;
            }
            snack(added + " ticket" + (added === 1 ? "" : "s") + " added to workflow queue");
            switchTab("tickets", { persist: true });
        }

        function processNext(index) {
            if (index >= items.length) {
                finish();
                return;
            }
            var item = items[index];
            var promise = item.selected.source !== "database"
                ? copyExternalTicketToCurrentWorkflow(item.payload, { silent: true })
                : assignTicketToCurrentWorkflow(item.ticket.id, item.payload, { silent: true });
            promise.then(function (result) {
                if (result && result.status === "added") added += 1;
                else if (result && result.status === "failed") failed += 1;
                processNext(index + 1);
            });
        }

        processNext(0);
    }

    function addWorkflowBoardTicketToQueue(ticketKey, btnEl) {
        if (!ticketKey) {
            snack("Could not add this ticket to the workflow", "error");
            return;
        }
        if (!hasWorkflowQueueTarget()) {
            snack("Select a workflow before adding tickets to its queue", "error");
            return;
        }
        var item = workflowBoardTicketByKey[ticketKey];
        if (!item) return;
        var state = workflowBoardTicketLinkState(item);
        if (!state.canDragToWorkflow) {
            if (state.isLinkedToWorkflow) snack("Ticket is already in this workflow queue");
            else if (state.blockedByMissingProject) snack("Link this board to a project before adding tickets to a workflow", "error");
            else snack("Cannot add this ticket right now", "error");
            return;
        }
        var payload = workflowBoardTicketDropPayload(ticketKey);
        if (!payload) return;
        if (btnEl) btnEl.disabled = true;
        var promise;
        if (isExternalWorkflowBoardPayload(payload)) {
            promise = copyExternalTicketToCurrentWorkflow(payload);
        } else if (isLocalDatabaseTicketId(payload.ticket_id)) {
            promise = assignTicketToCurrentWorkflow(payload.ticket_id, payload);
        } else {
            snack("Could not add this ticket to the workflow", "error");
            if (btnEl) btnEl.disabled = false;
            return;
        }
        if (promise && typeof promise.finally === "function") {
            promise.then(function (result) {
                if (result && result.status === "added") {
                    switchTab("tickets", { persist: true });
                }
            }).finally(function () {
                syncWorkflowBoardTicketRowUi(ticketKey);
            });
        }
    }

    function handleWorkflowTicketDropPayload(payloadOrId) {
        if (!payloadOrId) return;
        if (!hasWorkflowQueueTarget()) {
            snack("Select a workflow before adding tickets to its queue", "error");
            return;
        }
        if (typeof payloadOrId === "string" || typeof payloadOrId === "number") {
            if (isLocalDatabaseTicketId(payloadOrId)) {
                assignTicketToCurrentWorkflow(payloadOrId);
            }
            return;
        }
        if (payloadOrId.type === "workflow-board-ticket") {
            if (!payloadOrId.default_project_id) {
                snack("Link this board to a project before adding tickets to a workflow", "error");
                return;
            }
            var linkKey = workflowPayloadLinkKey(payloadOrId);
            if (linkKey && (workflowPendingTicketLinks[linkKey] || workflowLinkedExternalTicketKeys[linkKey])) {
                snack("Ticket is already linked to a workflow");
                return;
            }
            if (isExternalWorkflowBoardPayload(payloadOrId)) {
                copyExternalTicketToCurrentWorkflow(payloadOrId);
            } else if (isLocalDatabaseTicketId(payloadOrId.ticket_id)) {
                assignTicketToCurrentWorkflow(payloadOrId.ticket_id, payloadOrId);
            } else {
                snack("Could not add this ticket to the workflow", "error");
            }
        }
    }

    function persistWorkflowTicketQueueOrder() {
        if (!currentWorkflowId) return;
        var ids = workflowQueueTickets.map(function (t) { return t.id; }).filter(Boolean);
        api("PUT", "/tickets/workflows/" + encodeURIComponent(currentWorkflowId) + "/tickets/reorder", { ticket_ids: ids })
            .catch(function (e) { snack(e.message || "Failed to save ticket order", "error"); });
    }

    function moveWorkflowQueueTicket(dragId, targetId) {
        if (!dragId || !targetId || String(dragId) === String(targetId)) return;
        var from = -1;
        var to = -1;
        workflowQueueTickets.forEach(function (ticket, idx) {
            if (String(ticket.id) === String(dragId)) from = idx;
            if (String(ticket.id) === String(targetId)) to = idx;
        });
        if (from < 0 || to < 0) return;
        var item = workflowQueueTickets.splice(from, 1)[0];
        workflowQueueTickets.splice(to, 0, item);
        workflowQueueTickets.forEach(function (ticket, idx) { ticket.workflow_queue_position = idx; });
        renderWorkflowTickets(workflowQueueTickets);
        persistWorkflowTicketQueueOrder();
    }

    function workflowTicketPayloadFromDrop(evt) {
        var types = evt && evt.dataTransfer ? Array.prototype.slice.call(evt.dataTransfer.types || []) : [];
        if (types.indexOf("application/x-workflow-tab") !== -1 || workflowTabDragId) return null;
        if (workflowBoardDragPayload) return workflowBoardDragPayload;
        if (!evt.dataTransfer) return null;
        if (types.indexOf("application/x-workflow-board-ticket") === -1 &&
            types.indexOf("application/json") === -1 &&
            types.indexOf("text/plain") === -1) return null;
        var raw = evt.dataTransfer.getData("application/x-workflow-board-ticket")
            || evt.dataTransfer.getData("application/json")
            || "";
        if (raw) {
            try {
                var payload = JSON.parse(raw);
                if (payload && payload.type === "workflow-board-ticket") {
                    return payload;
                }
            } catch (e) {}
        }
        var plain = evt.dataTransfer.getData("text/plain") || "";
        return isLocalDatabaseTicketId(plain) ? plain : null;
    }

    function markWorkflowBoardTicketPending(payload) {
        if (!payload || !payload.ticket_key) return;
        var key = String(payload.ticket_key);
        syncWorkflowBoardTicketRowUi(key);
        var escapedKey = window.CSS && CSS.escape ? CSS.escape(key) : key.replace(/"/g, '\\"');
        var row = document.querySelector('.wf-board-ticket-row[data-ticket-key="' + escapedKey + '"]');
        if (!row) return;
        row.setAttribute("draggable", "false");
        row.classList.add("wf-board-ticket-pending");
    }

    function workflowTicketDropZoneRects() {
        var detail = document.getElementById("wf-detail");
        if (!detail || detail.classList.contains("hidden") || !currentWorkflowId) return [];
        var rects = [];
        var list = document.getElementById("wf-workflow-tickets-list");
        var tab = document.getElementById("wf-tab-tickets");
        var right = document.getElementById("wf-split-right");
        [list, tab, right].forEach(function (el) {
            if (!el) return;
            var rect = el.getBoundingClientRect();
            if (rect.width > 0 && rect.height > 0) rects.push(rect);
        });
        return rects;
    }

    function workflowDropZoneContainsPoint(evt) {
        if (!evt || typeof evt.clientX !== "number" || typeof evt.clientY !== "number") return false;
        var rects = workflowTicketDropZoneRects();
        for (var i = 0; i < rects.length; i++) {
            var rect = rects[i];
            if (evt.clientX >= rect.left && evt.clientX <= rect.right && evt.clientY >= rect.top && evt.clientY <= rect.bottom) {
                return true;
            }
        }
        return false;
    }

    function rememberWorkflowDragPoint(evt) {
        if (!evt) return;
        workflowLastDragPoint = { clientX: evt.clientX, clientY: evt.clientY };
    }

    function bindWorkflowTicketQueueRows(listEl) {
        listEl.querySelectorAll(".wf-workflow-ticket-row, .wf-loop-ticket-banner").forEach(function (row) {
            var isStatic = row.classList.contains("wf-workflow-ticket-row--static") || row.classList.contains("wf-loop-ticket-banner");
            row.addEventListener("click", function (evt) {
                if (evt.target.closest("button, a, input, textarea, select, .kb-ticket-list-desc, .kb-ticket-list-drag-handle")) return;
                selectWorkflowQueueTicket(row.dataset.ticketId || "", row);
            });
            row.addEventListener("dragend", function () {
                workflowQueueDragTicketId = null;
                listEl.querySelectorAll(".wf-workflow-ticket-row").forEach(function (r) {
                    r.classList.remove("ring-1", "ring-[#f97316]/50");
                });
            });
            row.addEventListener("dragover", function (evt) {
                if (isStatic) return;
                evt.preventDefault();
                row.classList.add("ring-1", "ring-[#f97316]/50");
            });
            row.addEventListener("dragleave", function () {
                row.classList.remove("ring-1", "ring-[#f97316]/50");
            });
            row.addEventListener("drop", function (evt) {
                if (isStatic) return;
                evt.preventDefault();
                evt.stopPropagation();
                row.classList.remove("ring-1", "ring-[#f97316]/50");
                if (workflowQueueDragTicketId) {
                    moveWorkflowQueueTicket(workflowQueueDragTicketId, row.dataset.ticketId || "");
                } else {
                    handleWorkflowTicketDropPayload(workflowTicketPayloadFromDrop(evt));
                }
            });
            var runBtn = row.querySelector(".wf-workflow-ticket-run");
            if (runBtn) {
                runBtn.addEventListener("click", function (evt) {
                    evt.preventDefault();
                    evt.stopPropagation();
                    openWorkflowRunPreview(runBtn.dataset.ticketId || "");
                });
            }
            var loopBtn = row.querySelector(".wf-workflow-ticket-loop");
            if (loopBtn) {
                loopBtn.addEventListener("click", function (evt) {
                    evt.preventDefault();
                    evt.stopPropagation();
                    openWorkflowTicketLoop(loopBtn.dataset.ticketId || "", row);
                });
            }
            var copyBtn = row.querySelector(".wf-workflow-ticket-copy");
            if (copyBtn) {
                copyBtn.addEventListener("click", function (evt) {
                    evt.preventDefault();
                    evt.stopPropagation();
                    selectWorkflowQueueTicket(copyBtn.dataset.ticketId || "", row);
                    copyWorkflowQueueTicket(copyBtn.dataset.ticketId || "");
                });
            }
            var orchestratorBtn = row.querySelector(".wf-workflow-ticket-orchestrator");
            if (orchestratorBtn) {
                orchestratorBtn.addEventListener("click", function (evt) {
                    evt.preventDefault();
                    evt.stopPropagation();
                    selectWorkflowQueueTicket(orchestratorBtn.dataset.ticketId || "", row);
                    sendWorkflowQueueTicketToOrchestrator(orchestratorBtn.dataset.ticketId || "", orchestratorBtn);
                });
            }
            var removeBtn = row.querySelector(".wf-workflow-ticket-remove");
            if (removeBtn) {
                removeBtn.addEventListener("click", function (evt) {
                    evt.preventDefault();
                    evt.stopPropagation();
                    selectWorkflowQueueTicket(removeBtn.dataset.ticketId || "", row);
                    removeWorkflowQueueTicket(removeBtn.dataset.ticketId || "");
                });
            }
            row.addEventListener("dblclick", function () {
                var id = row.dataset.ticketId || "";
                if (!id) return;
                openWorkflowTicketLoop(id, row);
            });
        });
    }

    function ensureWorkflowDropOverlay(list) {
        if (!list) return;
        list.classList.add("wf-workflow-ticket-drop-zone");
        if (list.querySelector(".wf-workflow-drop-overlay")) return;
        var overlay = document.createElement("div");
        overlay.className = "wf-workflow-drop-overlay";
        overlay.innerHTML = '<span class="wf-workflow-drop-overlay-label">Drop here</span>';
        list.appendChild(overlay);
    }

    function setWorkflowTicketDropTargetActive(active) {
        var list = document.getElementById("wf-workflow-tickets-list");
        if (list) {
            list.classList.toggle("is-drop-target", !!active);
            var hint = list.querySelector(".wf-workflow-drop-hint");
            if (hint) {
                var dropText = hint.getAttribute("data-hint-drop") || "Drop here";
                var defaultText = hint.getAttribute("data-hint-default") || hint.textContent;
                hint.textContent = active ? dropText : defaultText;
                hint.classList.toggle("is-drop-active", !!active);
            }
        }
    }

    function dragHasBoardTicket(evt) {
        if (workflowTabDragId) return false;
        if (workflowBoardDragPayload) return true;
        if (!evt || !evt.dataTransfer) return false;
        var types = Array.prototype.slice.call(evt.dataTransfer.types || []);
        return types.indexOf("application/x-workflow-board-ticket") !== -1 ||
            types.indexOf("application/json") !== -1;
    }

    function bindWorkflowTicketDropZone() {
        var tab = document.getElementById("wf-tab-tickets");
        var list = document.getElementById("wf-workflow-tickets-list");
        var empty = document.getElementById("wf-workflow-tickets-empty");
        var targets = [tab, list, empty].filter(Boolean);
        if (!targets.length) return;
        ensureWorkflowDropOverlay(list);

        function dragHasTicket(evt) {
            if (workflowTabDragId) return false;
            if (workflowQueueDragTicketId || workflowBoardDragPayload) return true;
            if (!evt.dataTransfer) return false;
            var types = Array.prototype.slice.call(evt.dataTransfer.types || []);
            return types.indexOf("application/json") !== -1 || types.indexOf("application/x-workflow-board-ticket") !== -1;
        }

        function setDropActive(active) {
            setWorkflowTicketDropTargetActive(active && !!workflowBoardDragPayload);
        }

        function resetDropTarget() {
            workflowDropZoneHoverDepth = 0;
            setDropActive(false);
        }

        targets.forEach(function (target) {
            if (target.dataset.workflowDropBound === "1") return;
            target.dataset.workflowDropBound = "1";
            target.addEventListener("dragenter", function (evt) {
                if (!dragHasTicket(evt)) return;
                rememberWorkflowDragPoint(evt);
                evt.preventDefault();
                if (dragHasBoardTicket(evt)) {
                    workflowDropZoneHoverDepth += 1;
                    setDropActive(true);
                }
            }, true);
            target.addEventListener("dragover", function (evt) {
                if (!dragHasTicket(evt)) return;
                rememberWorkflowDragPoint(evt);
                positionWorkflowBoardDragGhost(evt);
                evt.preventDefault();
                if (evt.dataTransfer) {
                    evt.dataTransfer.dropEffect = workflowQueueDragTicketId ? "move" : "copy";
                }
                if (dragHasBoardTicket(evt)) setDropActive(true);
            }, true);
            target.addEventListener("dragleave", function (evt) {
                if (!dragHasBoardTicket(evt)) return;
                workflowDropZoneHoverDepth = Math.max(0, workflowDropZoneHoverDepth - 1);
                if (workflowDropZoneHoverDepth === 0) setDropActive(false);
            }, true);
            target.addEventListener("drop", function (evt) {
                rememberWorkflowDragPoint(evt);
                evt.preventDefault();
                evt.stopPropagation();
                resetDropTarget();
                removeWorkflowBoardDragGhost();
                if (workflowQueueDragTicketId) return;
                handleWorkflowTicketDropPayload(workflowTicketPayloadFromDrop(evt));
                workflowBoardDragPayload = null;
                workflowLastDragPoint = null;
            }, true);
        });

        if (!workflowDropDocumentBound) {
            workflowDropDocumentBound = true;
            document.addEventListener("drag", function (evt) {
                if (workflowBoardDragGhostEl) positionWorkflowBoardDragGhost(evt);
            }, true);
            document.addEventListener("dragover", function (evt) {
                if (!dragHasTicket(evt)) return;
                if (workflowBoardDragGhostEl) positionWorkflowBoardDragGhost(evt);
                if (!workflowDropZoneContainsPoint(evt)) {
                    if (workflowDropZoneHoverDepth === 0) setDropActive(false);
                    return;
                }
                rememberWorkflowDragPoint(evt);
                evt.preventDefault();
                if (evt.dataTransfer) {
                    evt.dataTransfer.dropEffect = workflowQueueDragTicketId ? "move" : "copy";
                }
                if (dragHasBoardTicket(evt)) {
                    workflowDropZoneHoverDepth = Math.max(workflowDropZoneHoverDepth, 1);
                    setDropActive(true);
                }
            }, true);
            document.addEventListener("drop", function (evt) {
                if (!dragHasTicket(evt) || !workflowDropZoneContainsPoint(evt)) return;
                rememberWorkflowDragPoint(evt);
                evt.preventDefault();
                evt.stopPropagation();
                resetDropTarget();
                removeWorkflowBoardDragGhost();
                if (workflowQueueDragTicketId) return;
                handleWorkflowTicketDropPayload(workflowTicketPayloadFromDrop(evt));
                workflowBoardDragPayload = null;
                workflowLastDragPoint = null;
            }, true);
            document.addEventListener("dragend", function () {
                resetDropTarget();
                removeWorkflowBoardDragGhost();
            }, true);
        }
    }

    function statusBadgeClass(status) {
        var m = { pending: "bg-white/10 text-gray-400", running: "bg-blue-600/40 text-blue-300 animate-pulse",
            passed: "bg-green-600/40 text-green-300", failed: "bg-red-600/40 text-red-300",
            cancelled: "bg-gray-600/40 text-gray-400", skipped: "bg-yellow-600/40 text-yellow-300",
            waiting: "bg-amber-600/40 text-amber-300 animate-pulse" };
        return m[status] || "bg-white/10 text-gray-400";
    }

    function shouldSuppressCancelledText(status, text) {
        if (status !== "cancelled") return false;
        var normalized = String(text || "").trim().toLowerCase();
        return normalized === "cancelled by user" || normalized === "canceled by user";
    }

    function stepCardClass(status, isOpen) {
        var base = "step-card border rounded-lg";
        var open = isOpen ? " expanded" : "";
        if (status === "running") return base + " border-green-500/60 shadow-[0_0_0_1px_rgba(34,197,94,0.35)]" + open;
        if (status === "waiting") return base + " border-amber-500/60 shadow-[0_0_0_1px_rgba(245,158,11,0.35)]" + open;
        return base + " border-white/20" + open;
    }

    function headerButtonsHtml(step) {
        if (step.status === "waiting") {
            return '<button type="button" class="sh-continue-waiting inline-flex items-center justify-center w-6 h-6 rounded border border-amber-500/50 text-amber-400 hover:bg-amber-500/20" data-step-id="' + step.id + '" title="Continue">' + SVG_FORWARD + '</button>' +
                '<button type="button" class="sh-cancel inline-flex items-center justify-center w-6 h-6 rounded border border-red-500/50 text-red-400 hover:bg-red-500/20" data-step-id="' + step.id + '" title="Cancel">' + SVG_CANCEL + '</button>' +
                '<button type="button" class="sh-delete inline-flex items-center justify-center w-6 h-6 rounded border border-red-500/40 text-red-300 hover:bg-red-500/20" data-step-id="' + step.id + '" title="Delete step">' + SVG_TRASH + '</button>';
        }
        if (step.status === "running") {
            return '<button type="button" class="sh-stop inline-flex items-center justify-center w-6 h-6 rounded border border-orange-500/50 text-orange-400 hover:bg-orange-500/20" data-step-id="' + step.id + '" title="Stop Step">' + SVG_STOP + '</button>' +
                '<button type="button" class="sh-delete inline-flex items-center justify-center w-6 h-6 rounded border border-red-500/40 text-red-300 hover:bg-red-500/20" data-step-id="' + step.id + '" title="Delete step">' + SVG_TRASH + '</button>';
        }
        return '<button type="button" class="sh-run-isolated inline-flex items-center justify-center w-6 h-6 rounded border border-blue-500/50 text-blue-400 hover:bg-blue-500/20" data-step-id="' + step.id + '" title="Run Isolated">' + SVG_PLAY + '</button>' +
            '<button type="button" class="sh-run-continue inline-flex items-center justify-center w-6 h-6 rounded border border-green-500/50 text-green-400 hover:bg-green-500/20" data-step-id="' + step.id + '" title="Continue From Here">' + SVG_FORWARD + '</button>' +
            '<button type="button" class="sh-delete inline-flex items-center justify-center w-6 h-6 rounded border border-red-500/40 text-red-300 hover:bg-red-500/20" data-step-id="' + step.id + '" title="Delete step">' + SVG_TRASH + '</button>';
    }

    function bindStepHeaderActionHandlers(scopeEl) {
        if (!scopeEl) return;
        scopeEl.querySelectorAll(".sh-run-isolated").forEach(function (btn) {
            btn.addEventListener("click", function (e) { e.stopPropagation(); executeStep(parseInt(btn.dataset.stepId, 10)); });
        });
        scopeEl.querySelectorAll(".sh-run-continue").forEach(function (btn) {
            btn.addEventListener("click", function (e) { e.stopPropagation(); runFromStep(parseInt(btn.dataset.stepId, 10)); });
        });
        scopeEl.querySelectorAll(".sh-cancel").forEach(function (btn) {
            btn.addEventListener("click", function (e) { e.stopPropagation(); cancelStep(parseInt(btn.dataset.stepId, 10)); });
        });
        scopeEl.querySelectorAll(".sh-stop").forEach(function (btn) {
            btn.addEventListener("click", function (e) { e.stopPropagation(); stopStep(parseInt(btn.dataset.stepId, 10)); });
        });
        scopeEl.querySelectorAll(".sh-continue-waiting").forEach(function (btn) {
            btn.addEventListener("click", function (e) {
                e.stopPropagation();
                continueWaitingRun();
            });
        });
        scopeEl.querySelectorAll(".sh-delete").forEach(function (btn) {
            btn.addEventListener("click", function (e) {
                e.stopPropagation();
                var stepId = parseInt(btn.dataset.stepId, 10);
                confirmDeleteStep(stepId);
            });
        });
    }

    function applyLiveStepCardState(step) {
        var statusCls = loopStepStatusClass(step.status);
        var ringNode = document.querySelector('.wf-loop-ring-node[data-step-id="' + step.id + '"]');
        if (ringNode) {
            ringNode.classList.toggle("is-selected", expandedStepId === step.id);
            ringNode.classList.remove(
                "wf-loop-step-status--running",
                "wf-loop-step-status--waiting",
                "wf-loop-step-status--done",
                "wf-loop-step-status--failed"
            );
            if (statusCls) ringNode.classList.add(statusCls);
        }
        var listRow = document.querySelector('.wf-loop-list-row[data-step-id="' + step.id + '"]');
        if (listRow && step.status && step.status !== "pending") {
            var badge = listRow.querySelector(".wf-loop-list-status");
            if (!badge) {
                badge = document.createElement("span");
                badge.className = "wf-loop-list-status text-[10px] px-1.5 py-0.5 rounded bg-white/10 text-gray-300 capitalize";
                var titleRow = listRow.querySelector(".flex.items-center");
                if (titleRow) titleRow.appendChild(badge);
            }
            badge.textContent = step.status;
        }
    }

    // Extracted to wf_loop_editor.js (Loop Step Editor Modal & Loop Presets)
    function closeLoopPresetModal() { return _wfLoopEditor().closeLoopPresetModal.apply(null, arguments); }
    function closeLoopStepModal() { return _wfLoopEditor().closeLoopStepModal.apply(null, arguments); }
    function exportCurrentLoopPreset() { return _wfLoopEditor().exportCurrentLoopPreset.apply(null, arguments); }
    function importLoopPresetFile() { return _wfLoopEditor().importLoopPresetFile.apply(null, arguments); }
    function isStepEditorInteractionActive() { return _wfLoopEditor().isStepEditorInteractionActive.apply(null, arguments); }
    function loopStepToolIconsHtml() { return _wfLoopEditor().loopStepToolIconsHtml.apply(null, arguments); }
    function openLoopPresetModal() { return _wfLoopEditor().openLoopPresetModal.apply(null, arguments); }
    function openLoopStepModal() { return _wfLoopEditor().openLoopStepModal.apply(null, arguments); }
    function saveCurrentLoopAsPreset() { return _wfLoopEditor().saveCurrentLoopAsPreset.apply(null, arguments); }
    function syncLoopPresetCapacityHint() { return _wfLoopEditor().syncLoopPresetCapacityHint.apply(null, arguments); }
    function syncLoopStepSelectionUi() { return _wfLoopEditor().syncLoopStepSelectionUi.apply(null, arguments); }


    function initWorkflowLoopViewMode() {
        try {
            // v2 intentionally resets the old ring-first preference because
            // the execution timeline is now the primary Mission Control view.
            var saved = localStorage.getItem("wf_loop_view_v2");
            if (saved === "list" || saved === "ring") workflowLoopViewMode = saved;
        } catch (e) {}
    }

    function setWorkflowLoopViewMode(mode) {
        workflowLoopViewMode = mode === "list" ? "list" : "ring";
        try { localStorage.setItem("wf_loop_view_v2", workflowLoopViewMode); } catch (e) {}
        document.querySelectorAll(".wf-loop-view-toggle").forEach(function (btn) {
            var active = (btn.dataset.loopView || "ring") === workflowLoopViewMode;
            btn.classList.toggle("active", active);
            btn.classList.toggle("text-white", active);
            btn.classList.toggle("text-gray-400", !active);
        });
        var ringView = document.getElementById("wf-loop-ring-view");
        var listView = document.getElementById("wf-loop-list-view");
        if (ringView) ringView.classList.toggle("hidden", workflowLoopViewMode !== "ring");
        if (listView) listView.classList.toggle("hidden", workflowLoopViewMode !== "list");
        if (currentWorkflow && currentWorkflowId) renderSteps(currentWorkflow.steps || []);
    }

    function syncWorkflowLoopAddStepButton(steps) {
        var btn = document.getElementById("wf-add-step-btn");
        var countEl = document.getElementById("wf-loop-step-count");
        var count = Array.isArray(steps) ? steps.length : 0;
        var atMax = count >= WORKFLOW_LOOP_MAX_STEPS;
        var runLocked = workflowHasActiveRuns();
        if (countEl) countEl.textContent = count + (count === 1 ? " phase" : " phases");
        if (!btn) return;
        btn.disabled = atMax || runLocked;
        btn.title = runLocked
            ? "Cannot add steps while a run is active"
            : (atMax
                ? ("A loop can have at most " + WORKFLOW_LOOP_MAX_STEPS + " steps")
                : "Add a step to this loop");
    }

    function addWorkflowLoopStep() {
        if (!currentWorkflowId) return;
        if (workflowHasActiveRuns()) {
            snack("Cannot add steps while a run is active", "error");
            return;
        }
        var steps = (currentWorkflow && currentWorkflow.steps) || [];
        if (steps.length >= WORKFLOW_LOOP_MAX_STEPS) {
            snack("A loop can have at most " + WORKFLOW_LOOP_MAX_STEPS + " steps", "error");
            return;
        }
        openLoopStepModal({
            mode: "create",
            steps: steps,
            defaultName: "Step " + (steps.length + 1)
        });
    }

    function stepsForLoopView(steps) {
        steps = Array.isArray(steps) ? steps.slice() : [];
        var run = currentWorkflowActiveRun() || loopFeedActiveRun();
        if (!run || !run.current_step_id) return steps;
        if (!isRunActiveForTicketContext(run)) return steps;
        return steps.map(function (step) {
            if (String(step.id) !== String(run.current_step_id)) return step;
            var status = run.status === "waiting" ? "waiting" : "running";
            if (step.status === status) return step;
            return Object.assign({}, step, { status: status });
        });
    }

    function loopStepStatusClass(status) {
        if (status === "running") return "wf-loop-step-status--running";
        if (status === "waiting") return "wf-loop-step-status--waiting";
        if (status === "passed" || status === "completed") return "wf-loop-step-status--done";
        if (status === "failed" || status === "cancelled") return "wf-loop-step-status--failed";
        return "";
    }

    function loopStepInstructionPreview(step) {
        var text = String((step && (step.instruction || step.description)) || "").replace(/\s+/g, " ").trim();
        if (!text) return "No instruction yet";
        return text.length > 72 ? text.substring(0, 72) + "…" : text;
    }

    function loopStepPurpose(step) {
        var text = String((step && (step.instruction || step.description)) || "").replace(/\s+/g, " ").trim();
        if (!text) return "No purpose has been configured for this step.";
        var sentence = text.match(/^.*?[.!?](?:\s|$)/);
        var purpose = sentence ? sentence[0].trim() : text;
        return purpose.length > 180 ? purpose.substring(0, 177) + "…" : purpose;
    }

    function loopStepTimelineGroups() {
        var groups = loopFeedBuildStepGroups(latestLoopFeedItems || []);
        var map = {};
        groups.forEach(function (group) {
            if (group.step_id != null) map[String(group.step_id)] = group;
        });
        return map;
    }

    function loopTimelineItemSubtype(item) {
        return String((item && (item.subtype || item.title)) || "").replace(/ /g, "_").toLowerCase();
    }

    function loopStepRuntime(step, index, group, run) {
        group = group || { items: [], state: "pending" };
        var items = group.items || [];
        var startedItems = items.filter(function (item) { return loopTimelineItemSubtype(item) === "workflow_step_started"; });
        var completed = items.slice().reverse().filter(function (item) { return loopTimelineItemSubtype(item) === "workflow_step_completed"; })[0] || null;
        var routeItems = items.filter(function (item) { return loopTimelineItemSubtype(item) === "route_decided"; });
        var routeItem = routeItems.length ? routeItems[routeItems.length - 1] : null;
        var validation = items.slice().reverse().filter(function (item) { return loopTimelineItemSubtype(item) === "validation_recorded"; })[0] || null;
        var isCurrent = !!(run && run.current_step_id != null && String(run.current_step_id) === String(step.id));
        var state = isCurrent ? (String(run.status || "running").toLowerCase() === "waiting" ? "waiting" : "running") : (group.state || "pending");
        var endTs = completed && completed.ts ? completed.ts : (isCurrent ? Date.now() : 0);
        var started = startedItems.slice().reverse().filter(function (item) {
            return !endTs || !item.ts || item.ts <= endTs;
        })[0] || null;
        var duration = started && started.ts && endTs ? Math.max(0, Math.floor((endTs - started.ts) / 1000)) : 0;
        var decision = routeItem && routeItem.payload && routeItem.payload.decision ? routeItem.payload.decision : {};
        if (isCurrent && run && run.execution_route) decision = run.execution_route;
        var route = [decision.backend, decision.model_provider, decision.model].filter(Boolean).join(" / ");
        var resultItem = completed || validation;
        var outcome = resultItem ? String(resultItem.body || "").trim() : "";
        if (!outcome && resultItem && resultItem.detail && resultItem.detail.length) outcome = String(resultItem.detail[0] || "").trim();
        if (outcome.length > 240) outcome = outcome.substring(0, 237) + "…";
        var nextStep = currentWorkflow && Array.isArray(currentWorkflow.steps) ? currentWorkflow.steps[index + 1] : null;
        return {
            state: state,
            isCurrent: isCurrent,
            duration: duration,
            route: route,
            rationale: decision.rationale || "",
            outcome: outcome,
            nextStep: nextStep,
            attemptCount: routeItems.length,
            itemCount: items.filter(function (item) { return !loopFeedItemIsNoise(item); }).length
        };
    }

    function loopStepStatusLabel(state) {
        var labels = {
            pending: "Not started",
            running: "Running",
            waiting: "Waiting for you",
            passed: "Passed",
            failed: "Needs correction",
            cancelled: "Cancelled",
            skipped: "Skipped"
        };
        return labels[state] || workflowRunStatusLabel(state);
    }

    function loopStepContextSummary(run) {
        var telemetry = run && run.latest_context_telemetry && typeof run.latest_context_telemetry === "object" ? run.latest_context_telemetry : {};
        var parts = [];
        if (telemetry.prior_outcome_count) parts.push(telemetry.prior_outcome_count + " prior outcomes");
        if (telemetry.memory_fact_count) parts.push(telemetry.memory_fact_count + " memory facts");
        if (telemetry.reference_count) parts.push(telemetry.reference_count + " evidence refs");
        if (telemetry.estimated_input_tokens) {
            var tokenCount = parseInt(telemetry.estimated_input_tokens, 10) || 0;
            parts.push("~" + tokenCount.toLocaleString() + " input tokens" + (telemetry.compacted ? ", compacted" : ""));
        }
        return parts.join(" · ");
    }

    function loopStepHandoffHtml(runtime, nextStep) {
        if (!nextStep || (runtime.state !== "passed" && runtime.state !== "failed")) return "";
        var verb = runtime.state === "failed" ? "Failure evidence and correction notes" : "Validated output and result packet";
        return '<div class="wf-loop-handoff" aria-label="Step handoff">' +
            '<span class="wf-loop-handoff-line"></span>' +
            '<span><strong>' + esc(verb) + '</strong> carried into ' + esc(nextStep.name || "the next step") + '</span>' +
            '<span aria-hidden="true">↓</span>' +
        '</div>';
    }

    function selectLoopStep(stepId, steps) {
        steps = steps || (currentWorkflow && currentWorkflow.steps) || [];
        var step = steps.filter(function (s) { return s.id === stepId; })[0];
        if (!step) return;
        openLoopStepModal({ mode: "edit", step: step, steps: steps });
    }

    function renderLoopRingView(steps) {
        var el = document.getElementById("wf-loop-ring-view");
        if (!el) return;
        el.innerHTML = '<div class="wf-loop-empty text-sm text-gray-500 py-10 text-center">Loading ring view…</div>';
        ensureWorkflowRingView().then(function (view) {
            if (workflowLoopViewMode !== "ring") return;
            view.render({
                element: el,
                steps: steps,
                expandedStepId: expandedStepId,
                toolIcons: loopStepToolIconsHtml,
                escape: esc,
                orchestratorIcon: SVG_ORCHESTRATOR_BOT,
                syncSelection: syncLoopStepSelectionUi
            });
        }).catch(function () {
            el.innerHTML = '<div class="wf-loop-empty text-sm text-red-300 py-10 text-center">The ring view could not be loaded. Use Timeline to continue.</div>';
        });
    }

    function ensureWorkflowRingView() {
        if (window.DecisionsWorkflowRingView) return Promise.resolve(window.DecisionsWorkflowRingView);
        if (workflowRingViewPromise) return workflowRingViewPromise;
        workflowRingViewPromise = new Promise(function (resolve, reject) {
            var script = document.createElement("script");
            script.src = "/workflows/static/js/ring_view.js";
            script.async = true;
            script.onload = function () {
                if (window.DecisionsWorkflowRingView) resolve(window.DecisionsWorkflowRingView);
                else reject(new Error("Ring view did not register"));
            };
            script.onerror = reject;
            document.head.appendChild(script);
        });
        return workflowRingViewPromise;
    }

    function renderLoopListView(steps) {
        var el = document.getElementById("wf-steps-list");
        if (!el) return;
        if (!steps.length) {
            el.innerHTML = '<p class="text-sm text-gray-500 py-4 text-center">No steps yet. Click "+ Add step" to begin.</p>';
            return;
        }
        var run = currentWorkflowActiveRun() || loopFeedActiveRun();
        var groups = loopStepTimelineGroups();
        el.innerHTML = steps.map(function (step, index) {
            var selected = expandedStepId === step.id;
            var runtime = loopStepRuntime(step, index, groups[String(step.id)], run);
            var statusCls = loopStepStatusClass(runtime.state);
            var contextSummary = runtime.isCurrent ? loopStepContextSummary(run) : "";
            var lastActivity = runtime.isCurrent && run && run.last_activity ? run.last_activity.message : "";
            var nextText = runtime.isCurrent && runtime.nextStep
                ? ("Next: " + (runtime.nextStep.name || "the next workflow step"))
                : (runtime.isCurrent ? "This is the final workflow step." : "");
            return '<div class="wf-loop-list-row-wrap flex items-stretch gap-2 mb-2" data-step-id="' + step.id + '">' +
                '<span class="wf-loop-step-drag-handle kb-ticket-list-drag-handle step-drag-grip shrink-0 self-center" title="Drag to reorder step" aria-label="Drag to reorder step">' +
                    '<svg width="10" height="16" viewBox="0 0 10 16" fill="currentColor" aria-hidden="true">' +
                    '<circle cx="2.5" cy="2" r="1.2"/><circle cx="7.5" cy="2" r="1.2"/>' +
                    '<circle cx="2.5" cy="8" r="1.2"/><circle cx="7.5" cy="8" r="1.2"/>' +
                    '<circle cx="2.5" cy="14" r="1.2"/><circle cx="7.5" cy="14" r="1.2"/>' +
                    "</svg></span>" +
                '<div class="wf-loop-timeline-entry flex-1 min-w-0">' +
                '<button type="button" class="wf-loop-list-row wf-loop-timeline-card flex-1 min-w-0 text-left rounded-lg border ' + (selected ? "is-selected" : "") + (statusCls ? " " + statusCls : "") + '">' +
                    '<span class="wf-loop-timeline-rail"><span class="wf-loop-list-step-ball">' + (index + 1) + '</span><span class="wf-loop-timeline-connector"></span></span>' +
                    '<span class="wf-loop-timeline-content">' +
                        '<span class="wf-loop-timeline-head">' +
                            '<span class="wf-loop-timeline-title-wrap"><strong>' + esc(step.name || ("Step " + (index + 1))) + '</strong><small>' + esc(loopStepPurpose(step)) + '</small></span>' +
                            '<span class="wf-loop-timeline-status"><b>' + esc(loopStepStatusLabel(runtime.state)) + '</b>' +
                                (runtime.duration ? '<small>' + esc(formatElapsed(runtime.duration)) + '</small>' : '') +
                            '</span>' +
                        '</span>' +
                        '<span class="wf-loop-timeline-meta">' +
                            (runtime.route ? '<span class="wf-loop-route-chip">' + esc(runtime.route) + '</span>' : '') +
                            (loopStepToolIconsHtml(step, "wf-loop-list-tool-icons") || "") +
                            (runtime.attemptCount > 1 ? '<span>' + esc(runtime.attemptCount) + ' attempts</span>' : '') +
                            (runtime.itemCount ? '<span>' + esc(runtime.itemCount) + ' meaningful update' + (runtime.itemCount === 1 ? '' : 's') + '</span>' : '') +
                        '</span>' +
                        (runtime.outcome ? '<span class="wf-loop-timeline-result"><b>' + esc(runtime.state === "failed" ? "Why it needs correction" : (runtime.isCurrent ? "Latest check" : "Output")) + ':</b> ' + esc(runtime.outcome) + '</span>' : '') +
                        (runtime.isCurrent ? '<span class="wf-loop-current-work">' +
                            '<span><b>Input:</b> ' + esc(contextSummary || "Ticket scope and outputs from completed steps") + '</span>' +
                            '<span><b>Now:</b> ' + esc(lastActivity || "Waiting for the first worker update") + '</span>' +
                            '<span><b>' + esc(run && run.status === "waiting" ? "Your decision" : "After this") + ':</b> ' + esc(run && run.status === "waiting" ? (run.worker_question || "Review the requested decision before the run continues.") : nextText) + '</span>' +
                        '</span>' : '') +
                    '</span>' +
                "</button>" +
                loopStepHandoffHtml(runtime, runtime.nextStep) +
                "</div>" +
            "</div>";
        }).join("");
        syncLoopStepSelectionUi();
    }

    function markStepAsRunningLocally(stepId) {
        if (!currentWorkflow || !currentWorkflow.steps) return;
        var found = false;
        currentWorkflow.steps.forEach(function (s) {
            if (s.id === stepId) {
                s.status = "running";
                found = true;
            } else if (s.status === "running" || s.status === "waiting") {
                s.status = "pending";
            }
        });
        if (found) renderSteps(currentWorkflow.steps || []);
    }

    function startPolling() {
        if (pollTimer) return;
        pollTimer = setInterval(softRefresh, 3000);
    }
    function stopPolling() {
        if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    }

    // ── Version-based polling (fallback for when WebSocket is unavailable) ──
    function startVersionPolling() {
        stopVersionPolling();
        versionPollTimer = setInterval(checkVersion, 3000);
    }
    function stopVersionPolling() {
        if (versionPollTimer) { clearInterval(versionPollTimer); versionPollTimer = null; }
    }
    function checkVersion() {
        api("GET", "/workflows/version").then(function (data) {
            if (lastKnownVersion !== null && data.version !== lastKnownVersion) {
                // Version changed — refresh data
                loadList();
                if (currentWorkflowId) softRefresh();
            }
            lastKnownVersion = data.version;
        }).catch(function () {});
    }

    // ── WebSocket for real-time workflow updates ──
    function connectWebSocket() {
        if (ws && (ws.readyState === WebSocket.CONNECTING || ws.readyState === WebSocket.OPEN)) return;
        if (document.hidden) return;
        var proto = location.protocol === "https:" ? "wss:" : "ws:";
        var url = proto + "//" + location.host + "/api/workflows/ws";
        try {
            ws = new WebSocket(url);
        } catch (e) {
            if (!wsConnectFailedLogged) {
                console.warn("Workflow WS unavailable, using polling fallback", e);
                wsConnectFailedLogged = true;
            }
            startVersionPolling();
            wsReconnectTimer = setTimeout(connectWebSocket, wsReconnectDelay);
            wsReconnectDelay = Math.min(wsReconnectDelay * 2, 60000);
            return;
        }
        ws.onopen = function () {
            wsConnectFailedLogged = false;
            wsReconnectDelay = 5000;
            stopVersionPolling();
            if (wsReconnectTimer) { clearTimeout(wsReconnectTimer); wsReconnectTimer = null; }
        };
        ws.onmessage = function (evt) {
            try {
                var msg = JSON.parse(evt.data);
                if (msg.type === "workflow_updated") {
                    scheduleWorkflowLiveRefresh();
                }
            } catch (e) {
                console.warn("Workflow WS: bad message", e);
            }
        };
        ws.onclose = function () {
            ws = null;
            startVersionPolling();
            wsReconnectTimer = setTimeout(connectWebSocket, wsReconnectDelay);
            wsReconnectDelay = Math.min(wsReconnectDelay * 2, 60000);
        };
        ws.onerror = function () {
            if (!wsConnectFailedLogged) {
                console.warn("Workflow WS unavailable, using polling fallback");
                wsConnectFailedLogged = true;
            }
            startVersionPolling();
        };
    }

    function checkActiveRun() {
        if (!currentWorkflowId) return;
        api("GET", "/workflows/" + currentWorkflowId + "/active-run").then(function (data) {
            if (data && data.id) {
                startPolling();
            } else {
                stopPolling();
            }
            loadActiveRuns();
        }).catch(function () {});
    }

    function reorderStepsLocally(steps, draggedId, targetId) {
        if (!Array.isArray(steps)) return null;
        if (!draggedId || !targetId || draggedId === targetId) return null;
        var draggedIndex = steps.findIndex(function (s) { return s.id === draggedId; });
        var targetIndex = steps.findIndex(function (s) { return s.id === targetId; });
        if (draggedIndex < 0 || targetIndex < 0) return null;
        var reordered = steps.slice();
        var moved = reordered.splice(draggedIndex, 1)[0];
        reordered.splice(targetIndex, 0, moved);
        reordered.forEach(function (s, idx) { s.position = idx; });
        return reordered;
    }

    function persistStepOrder(workflowId, steps) {
        var orderedIds = (steps || []).map(function (s) { return s.id; });
        return api("PATCH", "/workflows/" + workflowId + "/steps/reorder", { step_ids: orderedIds });
    }

    function applyLoopStepReorder(steps, draggedId, targetId) {
        if (workflowHasActiveRuns()) {
            snack("Cannot reorder steps while a run is active", "error");
            return;
        }
        var reordered = reorderStepsLocally(steps, draggedId, targetId);
        if (!reordered) return;
        if (currentWorkflow) currentWorkflow.steps = reordered;
        renderSteps(reordered);
        persistStepOrder(currentWorkflowId, reordered)
            .then(function () {
                snack("Loop steps reordered");
            })
            .catch(function (e) {
                snack(e.message || "Failed to reorder steps", "error");
                loadDetail(currentWorkflowId);
            });
    }

    function enableLoopListStepDragAndDrop(steps) {
        var listEl = document.getElementById("wf-steps-list");
        if (!listEl || workflowHasActiveRuns()) return;

        var draggingStepId = null;
        listEl.querySelectorAll(".wf-loop-list-row-wrap").forEach(function (wrap) {
            var stepId = parseInt(wrap.dataset.stepId, 10);
            var handle = wrap.querySelector(".wf-loop-step-drag-handle");
            var rowBtn = wrap.querySelector(".wf-loop-list-row");
            if (!handle || !stepId) return;

            handle.setAttribute("draggable", "true");
            handle.addEventListener("click", function (evt) {
                evt.stopPropagation();
            });
            handle.addEventListener("dragstart", function (evt) {
                draggingStepId = stepId;
                wrap.classList.add("wf-loop-step-dragging");
                if (evt.dataTransfer) {
                    evt.dataTransfer.effectAllowed = "move";
                    evt.dataTransfer.setData("text/plain", String(stepId));
                }
            });
            handle.addEventListener("dragend", function () {
                draggingStepId = null;
                listEl.querySelectorAll(".wf-loop-step-drop-target").forEach(function (el) {
                    el.classList.remove("wf-loop-step-drop-target");
                });
                listEl.querySelectorAll(".wf-loop-step-dragging").forEach(function (el) {
                    el.classList.remove("wf-loop-step-dragging");
                });
            });

            wrap.addEventListener("dragover", function (evt) {
                if (!draggingStepId || draggingStepId === stepId) return;
                evt.preventDefault();
                wrap.classList.add("wf-loop-step-drop-target");
                if (evt.dataTransfer) evt.dataTransfer.dropEffect = "move";
            });
            wrap.addEventListener("dragleave", function () {
                wrap.classList.remove("wf-loop-step-drop-target");
            });
            wrap.addEventListener("drop", function (evt) {
                evt.preventDefault();
                wrap.classList.remove("wf-loop-step-drop-target");
                if (!draggingStepId || draggingStepId === stepId) return;
                applyLoopStepReorder(steps, draggingStepId, stepId);
            });

            if (rowBtn) {
                rowBtn.addEventListener("click", function () {
                    selectLoopStep(stepId, steps);
                });
            }
        });
    }

    function enableLoopRingStepDragAndDrop(steps) {
        var ringEl = document.getElementById("wf-loop-ring-view");
        if (!ringEl) return;
        ensureWorkflowRingView().then(function (view) {
            if (workflowLoopViewMode !== "ring") return;
            view.bind({
                element: ringEl,
                locked: workflowHasActiveRuns(),
                reorder: function (draggedId, targetId) {
                    applyLoopStepReorder(steps, draggedId, targetId);
                },
                select: function (stepId) { selectLoopStep(stepId, steps); }
            });
        });
    }

    function enableLoopStepDragAndDrop(steps) {
        if (workflowLoopViewMode === "list") {
            enableLoopListStepDragAndDrop(steps);
        } else {
            enableLoopRingStepDragAndDrop(steps);
        }
    }

    // ── Loop steps (ring + list) ──
    function renderSteps(steps) {
        steps = stepsForLoopView(Array.isArray(steps) ? steps : []);
        syncWorkflowLoopAddStepButton(steps);
        if (workflowLoopViewMode === "list") {
            renderLoopListView(steps);
        } else {
            renderLoopRingView(steps);
        }
        enableLoopStepDragAndDrop(steps);
        renderLoopRunTicketContext();
        syncLoopFeedPanelHeight();
    }

    // Extracted to wf_step_form.js (Legacy Step Form Builder & Step Execution Actions)
    function cancelStep() { return _wfStepForm().cancelStep.apply(null, arguments); }
    function confirmDeleteStep() { return _wfStepForm().confirmDeleteStep.apply(null, arguments); }
    function continueWaitingRun() { return _wfStepForm().continueWaitingRun.apply(null, arguments); }
    function continueWorkflowRun() { return _wfStepForm().continueWorkflowRun.apply(null, arguments); }
    function executeStep() { return _wfStepForm().executeStep.apply(null, arguments); }
    function runFromStep() { return _wfStepForm().runFromStep.apply(null, arguments); }
    function stopStep() { return _wfStepForm().stopStep.apply(null, arguments); }

    // Extracted to wf_activity_feed.js (Run History, Work Intake Inbox, Steering Memory & Loop Activity Feed)
    function clearWorkflowEvents() { return _wfActivityFeed().clearWorkflowEvents.apply(null, arguments); }
    function clearWorkflowExecutionSessions() { return _wfActivityFeed().clearWorkflowExecutionSessions.apply(null, arguments); }
    function clearWorkflowRunAudit() { return _wfActivityFeed().clearWorkflowRunAudit.apply(null, arguments); }
    function loadLoopActivityFeed() { return _wfActivityFeed().loadLoopActivityFeed.apply(null, arguments); }
    function loadOrchestratorTimeline() { return _wfActivityFeed().loadOrchestratorTimeline.apply(null, arguments); }
    function loadWorkIntakeInbox() { return _wfActivityFeed().loadWorkIntakeInbox.apply(null, arguments); }
    function loadWorkflowRunHistory() { return _wfActivityFeed().loadWorkflowRunHistory.apply(null, arguments); }
    function loadWorkflowSteeringMemory() { return _wfActivityFeed().loadWorkflowSteeringMemory.apply(null, arguments); }
    function loopFeedActiveRun() { return _wfActivityFeed().loopFeedActiveRun.apply(null, arguments); }
    function loopFeedBuildStepGroups() { return _wfActivityFeed().loopFeedBuildStepGroups.apply(null, arguments); }
    function loopFeedContextRun() { return _wfActivityFeed().loopFeedContextRun.apply(null, arguments); }
    function loopFeedItemIsNoise() { return _wfActivityFeed().loopFeedItemIsNoise.apply(null, arguments); }
    function renderContextRules() { return _wfActivityFeed().renderContextRules.apply(null, arguments); }
    function renderRuns() { return _wfActivityFeed().renderRuns.apply(null, arguments); }
    function restoreLoopFeedExpandedState() { return _wfActivityFeed().restoreLoopFeedExpandedState.apply(null, arguments); }
    function runRecordById() { return _wfActivityFeed().runRecordById.apply(null, arguments); }
    function submitLoopSteer() { return _wfActivityFeed().submitLoopSteer.apply(null, arguments); }
    function submitWorkIntakeCompose() { return _wfActivityFeed().submitWorkIntakeCompose.apply(null, arguments); }
    function switchRunsSubtab() { return _wfActivityFeed().switchRunsSubtab.apply(null, arguments); }
    function syncLoopFeedPanelHeight() { return _wfActivityFeed().syncLoopFeedPanelHeight.apply(null, arguments); }
    function syncLoopFeedRunSelect() { return _wfActivityFeed().syncLoopFeedRunSelect.apply(null, arguments); }
    function syncSteeringRunSelect() { return _wfActivityFeed().syncSteeringRunSelect.apply(null, arguments); }
    function syncWorkflowRunsTabVisibility() { return _wfActivityFeed().syncWorkflowRunsTabVisibility.apply(null, arguments); }
    function toggleLoopFeedExpanded() { return _wfActivityFeed().toggleLoopFeedExpanded.apply(null, arguments); }

    // ── Tabs ──
    function switchTab(tab, options) {
        options = options || {};
        if (tab === "runs") {
            var runsTabBtn = document.getElementById("wf-runs-tab-btn");
            if (runsTabBtn) runsTabBtn.classList.remove("hidden");
        }
        document.querySelectorAll(".wf-tab").forEach(function (btn) {
            btn.classList.toggle("active", btn.dataset.tab === tab);
        });
        document.querySelectorAll(".wf-tab-content").forEach(function (el) {
            el.classList.add("hidden");
            el.hidden = true;
        });
        var target = document.getElementById("wf-tab-" + tab);
        if (target) {
            target.classList.remove("hidden");
            target.hidden = false;
        }
        var scrollWrap = document.getElementById("wf-detail-tab-scroll");
        if (scrollWrap) scrollWrap.classList.toggle("wf-tab-scroll--loop", tab === "loop");
        var runAllBtn = document.getElementById("wf-run-all-btn");
        if (runAllBtn) runAllBtn.classList.toggle("hidden", tab !== "tickets");
        if (tab === "loop" && currentWorkflow) {
            loadWorkflowWorkspaceMemory();
            workflowRunsFilterTicketId = selectedWorkflowQueueTicketId;
            renderSteps(currentWorkflow.steps || []);
            restoreLoopFeedExpandedState();
            loadLoopActivityFeed({ quiet: true });
            syncLoopFeedPanelHeight();
        }
        if (tab === "cli") {
            loadWorkflowWorkspaceMemory();
            refreshWorkflowCliTab();
            loadWorkflowExecutionSessions({ quiet: true });
            requestAnimationFrame(syncWorkflowCliLayoutHeight);
        }
        if (tab === "runs") {
            loadActiveRuns();
            loadWorkflowExecutionSessions();
            loadWorkflowRunHistory({ quiet: true });
            loadOrchestratorTimeline({ quiet: true });
        }
        if (tab === "tickets") loadWorkflowTicketQueue();
        if (options.persist !== false) persistWorkflowDetailTab(tab);
        syncWorkflowCliAreaPresence({ reason: "switch-tab" });
    }

    // ── Presets ──
    function checkPresetsExist() {
        api("GET", "/workflows/presets").then(function (data) {
            var btn = document.getElementById("wf-presets-btn");
            if (btn) btn.classList.toggle("hidden", !data.length);
        }).catch(function () {});
    }

    function loadPresets() {
        var list = document.getElementById("wf-presets-list");
        if (!list) return;
        list.innerHTML = '<p class="text-xs text-gray-600">Loading...</p>';
        api("GET", "/workflows/presets").then(function (data) {
            var btn = document.getElementById("wf-presets-btn");
            if (btn) btn.classList.toggle("hidden", !data.length);
            var html = '';
            // Import button at top
            html += '<div class="mb-2 pb-2 border-b border-white/10">' +
                '<label class="flex items-center gap-2 px-2 py-1.5 rounded hover:bg-white/5 cursor-pointer text-sm text-blue-400">' +
                '<input type="file" class="hidden wf-import-file" accept=".dwf,.json">' +
                '📥 Import from file (.dwf / .json)' +
                '</label></div>';
            if (!data.length) {
                html += '<p class="text-xs text-gray-600">No presets found. Export a workflow to create one.</p>';
            } else {
                html += data.map(function (p) {
                    var badges = '';
                    if (p.bundle) badges += '<span class="text-xs text-purple-400" title="Bundle with assets">📦</span>';
                    if (p.has_recordings) badges += '<span class="text-xs text-yellow-400" title="Includes recordings">⏺</span>';
                    if (p.has_screenshots) badges += '<span class="text-xs text-green-400" title="Includes screenshots">🖼</span>';
                    return '<div class="flex items-center gap-2 rounded px-2 py-1.5 hover:bg-white/5 cursor-pointer wf-preset-item" data-filename="' + esc(p.filename) + '">' +
                        '<span class="text-sm text-white truncate flex-1">' + esc(p.name) + '</span>' +
                        badges +
                        '<span class="text-xs text-gray-500">' + (p.step_count || 0) + ' steps</span>' +
                    '</div>';
                }).join('');
            }
            list.innerHTML = html;
            // Preset click handlers
            list.querySelectorAll(".wf-preset-item").forEach(function (item) {
                item.addEventListener("click", function () {
                    var fname = item.dataset.filename;
                    api("POST", "/workflows/presets/" + encodeURIComponent(fname) + "/load")
                        .then(function (data) {
                            snack("Preset loaded");
                            document.getElementById("wf-presets-dropdown").classList.add("hidden");
                            selectWorkflow(data.id);
                            loadList();
                        })
                        .catch(function () { snack("Failed to load preset", "error"); });
                });
            });
            // Import file handler
            var importInput = list.querySelector(".wf-import-file");
            if (importInput) {
                importInput.addEventListener("change", function () {
                    if (!importInput.files.length) return;
                    var fd = new FormData();
                    fd.append("file", importInput.files[0]);
                    fetch(API + "/workflows/import", { method: "POST", body: fd })
                        .then(function (r) { return r.json(); })
                        .then(function (data) {
                            if (data.id) {
                                snack("Workflow imported");
                                document.getElementById("wf-presets-dropdown").classList.add("hidden");
                                selectWorkflow(data.id);
                                loadList();
                            } else {
                                snack(data.detail || "Import failed", "error");
                            }
                        })
                        .catch(function () { snack("Import failed", "error"); });
                    importInput.value = "";
                });
            }
        }).catch(function () { list.innerHTML = '<p class="text-xs text-red-400">Failed to load presets.</p>'; });
    }

    // ── Event bindings ──
    function init() {
        document.addEventListener("click", function () {
            closeWorkflowContextMenu();
            closeWorkflowQueueMetricMenu();
        });
        document.addEventListener("click", function (evt) {
            var btn = evt.target && evt.target.closest ? evt.target.closest(".wf-ui-feedback-btn") : null;
            if (!btn) return;
            evt.preventDefault();
            evt.stopPropagation();
            submitUiTasteFeedback(btn);
        });
        document.addEventListener("keydown", function (evt) {
            if (evt.key === "Escape") {
                closeWorkflowContextMenu();
                closeWorkflowQueueMetricMenu();
            }
        });
        if (window.DecisionsListKeyboard) {
            window.DecisionsListKeyboard.bind({
                listEl: "wf-list",
                namespace: "workflows",
                rowSelector: "[data-id]",
                axis: "horizontal",
                selectOnNavigate: true,
                getRowId: function(row) { return parseInt(row.dataset.id, 10); },
                getSelectedId: function() { return currentWorkflowId; },
                onSelect: function(id) { selectWorkflow(id); },
                onDelete: function(id) { deleteWorkflowById(id); },
                pageGuard: function() { return !!document.getElementById("wf-list"); },
                shouldSkip: function() { return isWorkflowQueueKeyboardContext(); },
            });
            window.DecisionsListKeyboard.bind({
                listEl: "wf-workflow-tickets-list",
                namespace: "workflow-queue",
                rowSelector: ".wf-workflow-ticket-row",
                axis: "vertical",
                selectOnNavigate: true,
                documentNavigate: true,
                getRowId: function(row) { return row.dataset.ticketId || ""; },
                getSelectedId: function() { return selectedWorkflowQueueTicketId; },
                onSelect: function(id, row) { selectWorkflowQueueTicket(id, row); },
                onEnter: function(id) {
                    if (id) openWorkflowRunPreview(id);
                },
                onDelete: function(id) {
                    removeWorkflowQueueTicket(id);
                },
                pageGuard: isWorkflowQueueKeyboardContext,
                shouldSkip: function() {
                    var modal = document.getElementById("kb-ticket-modal");
                    return !!(modal && !modal.classList.contains("hidden"));
                },
            });
        }

        function resetWorkflowCreateModalFields() {
            var nameEl = document.getElementById("wf-new-name");
            var descEl = document.getElementById("wf-builder-desc");
            var errEl = document.getElementById("wf-builder-error");
            if (nameEl) nameEl.value = "";
            if (descEl) descEl.value = "";
            if (errEl) {
                errEl.textContent = "";
                errEl.classList.add("hidden");
            }
        }

        function closeWorkflowCreateModal() {
            var modal = document.getElementById("wf-create-modal");
            if (modal) modal.classList.add("hidden");
            resetWorkflowCreateModalFields();
        }

        function openWorkflowCreateModal() {
            var modal = document.getElementById("wf-create-modal");
            resetWorkflowCreateModalFields();
            if (modal) modal.classList.remove("hidden");
            var nameEl = document.getElementById("wf-new-name");
            if (nameEl) nameEl.focus();
        }

        function submitWorkflowCreate() {
            var nameEl = document.getElementById("wf-new-name");
            var descEl = document.getElementById("wf-builder-desc");
            var createBtn = document.getElementById("wf-create-btn");
            var errEl = document.getElementById("wf-builder-error");
            var name = String((nameEl && nameEl.value) || "").trim() || "Untitled Workflow";
            var desc = String((descEl && descEl.value) || "").trim();
            if (errEl) errEl.classList.add("hidden");

            function setBusy(busy, label) {
                if (!createBtn) return;
                createBtn.disabled = !!busy;
                createBtn.textContent = label || "Create";
            }

            setBusy(true, desc ? "Planning..." : "Creating...");

            function finishCreate(data, message) {
                closeWorkflowCreateModal();
                snack(message);
                selectWorkflow(data.id);
                loadList();
            }

            if (desc) {
                api("POST", "/workflows/plan", { instruction: desc, name: name })
                    .then(function (data) {
                        if (!data || data.id == null) {
                            throw new Error("Failed to plan workflow");
                        }
                        return data;
                    })
                    .then(function (data) {
                        var stepCount = data.steps ? data.steps.length : 0;
                        finishCreate(data, "Workflow created — " + stepCount + " step" + (stepCount === 1 ? "" : "s"));
                    })
                    .catch(function (e) {
                        if (errEl) {
                            errEl.textContent = e.message || "Failed to plan workflow";
                            errEl.classList.remove("hidden");
                        } else {
                            snack(e.message || "Failed to plan workflow", "error");
                        }
                    })
                    .finally(function () { setBusy(false); });
                return;
            }

            api("POST", "/workflows", { name: name, description: "" })
                .then(function (data) { finishCreate(data, "Workflow created"); })
                .catch(function (e) {
                    if (errEl) {
                        errEl.textContent = e.message || "Failed to create workflow";
                        errEl.classList.remove("hidden");
                    } else {
                        snack(e.message || "Failed to create workflow", "error");
                    }
                })
                .finally(function () { setBusy(false); });
        }

        function openWorkflowExecutionSetup() {
            if (typeof window.openWorkflowExecutionSetup === "function") {
                window.openWorkflowExecutionSetup();
                return;
            }
            var legacySetupBtn = document.getElementById("wf-sr-llm-btn");
            if (legacySetupBtn) legacySetupBtn.click();
        }

        var menuBtn = document.getElementById("wf-menu-btn");
        if (menuBtn) {
            menuBtn.addEventListener("click", openWorkflowExecutionSetup);
        }
        var newWorkflowBtn = document.getElementById("wf-new-workflow-btn");
        if (newWorkflowBtn) {
            newWorkflowBtn.addEventListener("click", openWorkflowCreateModal);
        }

        var createModal = document.getElementById("wf-create-modal");
        var createModalClose = document.getElementById("wf-create-modal-close");
        var createCancelBtn = document.getElementById("wf-create-cancel");
        if (createModalClose) createModalClose.addEventListener("click", closeWorkflowCreateModal);
        if (createCancelBtn) createCancelBtn.addEventListener("click", closeWorkflowCreateModal);
        if (createModal) {
            createModal.addEventListener("click", function (e) {
                if (e.target === createModal) closeWorkflowCreateModal();
            });
        }
        document.addEventListener("keydown", function (evt) {
            var modal = document.getElementById("wf-create-modal");
            if (!modal || modal.classList.contains("hidden")) return;
            if (evt.key === "Escape") {
                evt.preventDefault();
                closeWorkflowCreateModal();
            }
        });

        var createBtn = document.getElementById("wf-create-btn");
        if (createBtn) createBtn.addEventListener("click", submitWorkflowCreate);

        // Tabs
        document.querySelectorAll(".wf-tab").forEach(function (btn) {
            btn.addEventListener("click", function () {
                switchTab(btn.dataset.tab);
                if (btn.dataset.tab === "runs" || btn.dataset.tab === "tickets") loadActiveRuns();
            });
        });

        var refreshActiveRuns = document.getElementById("wf-refresh-active-runs");
        if (refreshActiveRuns) {
            refreshActiveRuns.addEventListener("click", function () {
                loadActiveRuns();
                loadWorkflowExecutionSessions();
            });
        }
        var refreshIntakeInbox = document.getElementById("wf-refresh-intake-inbox");
        if (refreshIntakeInbox) {
            refreshIntakeInbox.addEventListener("click", function () {
                loadWorkIntakeInbox();
            });
        }
        var intakeSubmit = document.getElementById("wf-intake-submit");
        if (intakeSubmit) {
            intakeSubmit.addEventListener("click", submitWorkIntakeCompose);
        }
        var intakeCompose = document.getElementById("wf-intake-compose");
        if (intakeCompose) {
            intakeCompose.addEventListener("keydown", function (evt) {
                if (evt.key === "Enter") {
                    evt.preventDefault();
                    submitWorkIntakeCompose();
                }
            });
        }
        var workflowExecutionRefresh = document.getElementById("wf-refresh-execution-sessions");
        if (workflowExecutionRefresh) {
            workflowExecutionRefresh.addEventListener("click", function () {
                loadWorkflowExecutionSessions();
            });
        }
        var orchestratorRefresh = document.getElementById("wf-refresh-orchestrator-events");
        if (orchestratorRefresh) {
            orchestratorRefresh.addEventListener("click", function () {
                loadOrchestratorTimeline();
            });
        }
        var steeringRefresh = document.getElementById("wf-refresh-steering-memory");
        if (steeringRefresh) {
            steeringRefresh.addEventListener("click", function () {
                loadWorkflowSteeringMemory();
            });
        }
        var steeringRunSelect = document.getElementById("wf-steering-run-select");
        if (steeringRunSelect) {
            steeringRunSelect.addEventListener("change", function () {
                workflowMemoryRunId = steeringRunSelect.value || null;
                loopFeedRunId = workflowMemoryRunId;
                loadWorkflowSteeringMemory({ quiet: true });
                loadLoopActivityFeed({ quiet: true });
            });
        }
        var loopFeedRunSelect = document.getElementById("wf-loop-feed-run-select");
        if (loopFeedRunSelect) {
            loopFeedRunSelect.addEventListener("change", function () {
                loopFeedRunId = loopFeedRunSelect.value || null;
                workflowMemoryRunId = loopFeedRunId;
                loadLoopActivityFeed({ quiet: true });
            });
        }
        var loopFeedExpandBtn = document.getElementById("wf-loop-feed-expand-btn");
        if (loopFeedExpandBtn) {
            loopFeedExpandBtn.addEventListener("click", function () {
                toggleLoopFeedExpanded();
            });
        }
        restoreLoopFeedExpandedState();
        var loopFeedSteerBtn = document.getElementById("wf-loop-feed-steer-btn");
        if (loopFeedSteerBtn) {
            loopFeedSteerBtn.addEventListener("click", function () {
                submitLoopSteer();
            });
        }
        var loopFeedInput = document.getElementById("wf-loop-feed-input");
        if (loopFeedInput) {
            loopFeedInput.addEventListener("keydown", function (evt) {
                if (evt.key === "Enter" && !evt.shiftKey) {
                    evt.preventDefault();
                    submitLoopSteer();
                }
            });
        }
        var loopFeedMessages = document.getElementById("wf-loop-feed-messages");
        if (loopFeedMessages) {
            loopFeedMessages.addEventListener("scroll", function () {
                var el = loopFeedMessages;
                loopFeedScrollPinned = (el.scrollHeight - el.scrollTop - el.clientHeight) < 48;
            });
        }
        bindWorkflowTicketDropZone();
        initWorkflowBoardTicketMouseDrag();

        var runAllBtn = document.getElementById("wf-run-all-btn");
        if (runAllBtn) runAllBtn.addEventListener("click", runAllWorkflowQueueTickets);
        var harnessBtn = document.getElementById("wf-harness-handoff-btn");
        if (harnessBtn) harnessBtn.addEventListener("click", openWorkflowHarnessModal);
        var refreshRunHistory = document.getElementById("wf-refresh-run-history");
        if (refreshRunHistory) refreshRunHistory.addEventListener("click", function () { loadWorkflowRunHistory({ quiet: false }); });
        var runsHistoryPane = document.getElementById("wf-runs-pane-history");
        if (runsHistoryPane) {
            runsHistoryPane.addEventListener("click", function (evt) {
                var clearFilter = evt.target.closest(".wf-runs-clear-filter");
                if (clearFilter) {
                    evt.preventDefault();
                    workflowRunsFilterTicketId = null;
                    loadWorkflowRunHistory({ quiet: false });
                    return;
                }
                var rerunBtn = evt.target.closest(".wf-run-item-rerun");
                if (rerunBtn) {
                    evt.preventDefault();
                    evt.stopPropagation();
                    var tid = rerunBtn.dataset.ticketId || "";
                    if (tid) openWorkflowRunPreview(tid);
                    return;
                }
                var item = evt.target.closest(".wf-run-item");
                if (!item || evt.target.closest(".wf-run-item-rerun")) return;
                focusWorkflowRun(item.dataset.runId || "", {
                    ticketId: item.dataset.ticketId || "",
                    switchTab: "loop"
                });
            });
        }

        var activeRunsScopeEl = document.getElementById("wf-active-runs-scope");
        if (activeRunsScopeEl) {
            activeRunsScopeEl.addEventListener("change", function () {
                activeRunsScope = activeRunsScopeEl.value === "current" ? "current" : "all";
                loadActiveRuns();
            });
        }
        document.querySelectorAll(".wf-runs-subtab").forEach(function (btn) {
            btn.addEventListener("click", function () {
                switchRunsSubtab(btn.dataset.runsTab || "active");
            });
        });
        switchRunsSubtab(workflowRunsSubtab);

        var workflowBoardSelect = document.getElementById("wf-board-select");
        if (workflowBoardSelect) {
            workflowBoardSelect.addEventListener("change", function () {
                workflowBoardSelectionExplicit = true;
                if (workflowBoardSelect.value) loadWorkflowBoardTickets(workflowBoardSelect.value);
                renderWorkflowTickets(workflowQueueTickets);
                disconnectWorkflowCliWs();
                syncWorkflowCliAreaPresence({ reason: "board-change" });
                refreshWorkflowCliTabIfVisible();
            });
        }
        var boardTicketList = document.getElementById("wf-board-ticket-list");
        if (boardTicketList) {
            boardTicketList.addEventListener("click", function (evt) {
                var addAllBtn = evt.target.closest(".wf-lane-add-all-board-tickets");
                if (!addAllBtn) return;
                evt.preventDefault();
                evt.stopPropagation();
                addAllBoardTicketsToWorkflow(addAllBtn.dataset.laneId || "");
            });
        }
        var workflowBoardEdit = document.getElementById("wf-edit-board-link");
        if (workflowBoardEdit) {
            workflowBoardEdit.addEventListener("click", openWorkflowBoardEditModal);
        }
        document.querySelectorAll(".kb-tm-tab").forEach(function (btn) {
            btn.addEventListener("click", function () { switchWorkflowTicketTab(btn.dataset.ttab || "details"); });
        });
        var ticketClose = document.getElementById("kb-modal-close");
        if (ticketClose) ticketClose.addEventListener("click", closeWorkflowTicketModal);
        var ticketCancel = document.getElementById("kb-modal-cancel");
        if (ticketCancel) ticketCancel.addEventListener("click", closeWorkflowTicketModal);
        var ticketModal = document.getElementById("kb-ticket-modal");
        if (ticketModal) {
            ticketModal.addEventListener("click", function (evt) {
                if (evt.target === ticketModal) closeWorkflowTicketModal();
            });
        }
        var ticketSave = document.getElementById("kb-modal-save");
        if (ticketSave) {
            ticketSave.addEventListener("click", function () {
                var state = workflowTicketModalState;
                var ticket = state && state.ticket ? state.ticket : null;
                var selected = state && state.context && state.context.selected ? state.context.selected : {};
                if (!ticket || !ticket.id || !state || !state.isLocal) return;
                var payload = {
                    title: document.getElementById("kb-modal-ticket-title").value.trim(),
                    description: document.getElementById("kb-modal-ticket-desc").value,
                    priority: (document.querySelector("#kb-modal-priority-btns button.bg-\\[\\#f97316\\]") || {}).dataset ? document.querySelector("#kb-modal-priority-btns button.bg-\\[\\#f97316\\]").dataset.pri : "medium",
                    complexity: document.getElementById("kb-modal-ticket-complexity").value,
                    time_estimate: document.getElementById("kb-modal-ticket-estimate").value.trim(),
                    time_spent: document.getElementById("kb-modal-ticket-duration").value.trim()
                };
                api("PUT", "/tickets/tickets/" + encodeURIComponent(ticket.id), payload)
                    .then(function () {
                        snack("Ticket saved");
                        closeWorkflowTicketModal();
                        var viewPatch = {
                            title: payload.title,
                            priority: payload.priority,
                            complexity: payload.complexity
                        };
                        if (!syncWorkflowQueueTicketView(ticket.id, viewPatch)) {
                            loadWorkflowTicketQueue();
                        } else {
                            refreshWorkflowCliTabIfVisible();
                        }
                        syncWorkflowBoardTicketView(ticket.id, viewPatch);
                    })
                    .catch(function (e) { snack(e.message || "Failed to save ticket", "error"); });
            });
        }
        var ticketDelete = document.getElementById("kb-modal-delete");
        if (ticketDelete) {
            ticketDelete.addEventListener("click", function () {
                var state = workflowTicketModalState;
                var ticket = state && state.ticket ? state.ticket : null;
                var selected = state && state.context ? state.context.selected : {};
                if (!ticket || !ticket.id || !state || !state.isLocal || !state.canDelete) return;
                showConfirmModal({
                    title: "Delete ticket",
                    message: "Delete this ticket? This cannot be undone.",
                    confirmLabel: "Delete",
                    onConfirm: function () {
                        api("DELETE", "/tickets/tickets/" + encodeURIComponent(ticket.id))
                            .then(function () {
                                snack("Ticket deleted");
                                closeWorkflowTicketModal();
                                loadWorkflowTicketQueue();
                                if (selected && selected.value) loadWorkflowBoardTickets(selected.value);
                            })
                            .catch(function (e) { snack(e.message || "Failed to delete ticket", "error"); });
                    }
                });
            });
        }
        var addLinkBtn = document.getElementById("kb-modal-add-link");
        if (addLinkBtn) addLinkBtn.addEventListener("click", addWorkflowTicketLink);
        var linkUrlInput = document.getElementById("kb-modal-link-url");
        if (linkUrlInput) {
            linkUrlInput.addEventListener("keydown", function (e) {
                if (e.key === "Enter") addWorkflowTicketLink();
            });
        }
        var uploadBtn = document.getElementById("kb-modal-upload-btn");
        var fileInput = document.getElementById("kb-modal-file-input");
        if (uploadBtn && fileInput) {
            uploadBtn.addEventListener("click", function () { fileInput.click(); });
            fileInput.addEventListener("change", function () {
                uploadWorkflowTicketFiles(fileInput.files);
                fileInput.value = "";
            });
        }
        var addTodoBtn = document.getElementById("kb-modal-add-todo");
        if (addTodoBtn) addTodoBtn.addEventListener("click", addWorkflowTicketTodo);
        var todoInput = document.getElementById("kb-modal-todo-input");
        if (todoInput) {
            todoInput.addEventListener("keydown", function (e) {
                if (e.key === "Enter") addWorkflowTicketTodo();
            });
        }
        document.querySelectorAll("#kb-modal-priority-btns button").forEach(function (btn) {
            btn.addEventListener("click", function () {
                document.querySelectorAll("#kb-modal-priority-btns button").forEach(function (b) {
                    b.classList.remove("bg-[#f97316]", "text-white");
                    b.classList.add("text-gray-400");
                });
                btn.classList.add("bg-[#f97316]", "text-white");
                btn.classList.remove("text-gray-400");
            });
        });

        var addContextItemBtn = document.getElementById("wf-config-add-context-item-btn");
        if (addContextItemBtn) {
            addContextItemBtn.addEventListener("click", function () {
                if (!currentWorkflowId) return;
                var statusEl = document.getElementById("wf-config-context-save-status");
                if (statusEl) statusEl.textContent = "Saving...";
                api("POST", "/workflows/" + currentWorkflowId + "/context-items", {
                    title: "Context Rule",
                    content: "",
                    notes: ""
                }).then(function () {
                    if (statusEl) { statusEl.textContent = "Saved"; setTimeout(function () { if (statusEl) statusEl.textContent = ""; }, 1500); }
                    loadDetail(currentWorkflowId);
                    refreshWorkflowConfigPanel();
                }).catch(function () {
                    if (statusEl) statusEl.textContent = "Save failed";
                });
            });
        }

        // Presets dropdown (cog icon)
        var presetsBtn = document.getElementById("wf-presets-btn");
        var presetsDropdown = document.getElementById("wf-presets-dropdown");
        if (presetsBtn && presetsDropdown) {
            presetsBtn.addEventListener("click", function (e) {
                e.stopPropagation();
                var isHidden = presetsDropdown.classList.contains("hidden");
                presetsDropdown.classList.toggle("hidden");
                if (isHidden) loadPresets();
            });
            presetsDropdown.addEventListener("click", function (e) { e.stopPropagation(); });
            document.addEventListener("click", function () { presetsDropdown.classList.add("hidden"); });
        }

        // Stop + Reset workflow
        var stopResetBtn = document.getElementById("wf-stop-reset-btn");
        if (stopResetBtn) {
            stopResetBtn.addEventListener("click", function () {
                if (!currentWorkflowId) return;
                showConfirmModal({
                    title: "Stop active runs",
                    message: "Stop all active runs for this workflow?\n\nThis will cancel active runs and reset workflow step states/results.",
                    confirmLabel: "Stop",
                    onConfirm: function () {
                        api("POST", "/workflows/" + currentWorkflowId + "/stop-reset")
                            .then(function (data) {
                                snack(workflowFeedbackText(data, "Active runs stopped"));
                                stopPolling();
                                loadDetail(currentWorkflowId);
                                loadActiveRuns();
                            })
                            .catch(function (e) { snack(workflowErrorText(e, "Failed to stop active runs"), "error"); });
                    },
                });
            });
        }
        var clearRunsBtn = document.getElementById("wf-clear-runs-btn");
        if (clearRunsBtn) {
            clearRunsBtn.addEventListener("click", clearWorkflowRunAudit);
        }
        var tabRunStopBtn = document.getElementById("wf-tab-run-stop");
        if (tabRunStopBtn) {
            tabRunStopBtn.addEventListener("click", function () {
                cancelWorkflowRun(tabRunStopBtn.dataset.workflowId, tabRunStopBtn.dataset.runId, tabRunStopBtn);
            });
        }
        var clearExecutionSessionsBtn = document.getElementById("wf-clear-execution-sessions");
        if (clearExecutionSessionsBtn) {
            clearExecutionSessionsBtn.addEventListener("click", clearWorkflowExecutionSessions);
        }
        var clearOrchestratorEventsBtn = document.getElementById("wf-clear-orchestrator-events");
        if (clearOrchestratorEventsBtn) {
            clearOrchestratorEventsBtn.addEventListener("click", clearWorkflowEvents);
        }

        initWorkflowLoopViewMode();
        setWorkflowLoopViewMode(workflowLoopViewMode);
        document.querySelectorAll(".wf-loop-view-toggle[data-loop-view]").forEach(function (btn) {
            btn.addEventListener("click", function () {
                setWorkflowLoopViewMode(btn.dataset.loopView || "ring");
            });
        });
        bindWorkflowCliTabControls();
        document.addEventListener("visibilitychange", function () {
            if (document.hidden) {
                stopWorkflowRealtime();
                setWorkflowCliAreaPresence(false, { reason: "hidden" });
                return;
            }
            resumeWorkflowRealtime();
            syncWorkflowCliAreaPresence({ reason: "visible" });
        });
        window.addEventListener("pagehide", function () {
            stopWorkflowRealtime();
            setWorkflowCliAreaPresence(false, { reason: "pagehide" });
        });
        window.addEventListener("beforeunload", function () {
            stopWorkflowRealtime();
        });

        // Add step
        var addStepBtn = document.getElementById("wf-add-step-btn");
        if (addStepBtn) {
            addStepBtn.addEventListener("click", addWorkflowLoopStep);
        }
        var loopPresetMode = document.getElementById("wf-loop-preset-mode");
        if (loopPresetMode) {
            loopPresetMode.addEventListener("change", syncLoopPresetCapacityHint);
        }
        var loopPresetsBtn = document.getElementById("wf-loop-presets-btn");
        if (loopPresetsBtn) loopPresetsBtn.addEventListener("click", openLoopPresetModal);
        var loopPresetClose = document.getElementById("wf-loop-preset-close");
        if (loopPresetClose) loopPresetClose.addEventListener("click", closeLoopPresetModal);
        var loopPresetModal = document.getElementById("wf-loop-preset-modal");
        if (loopPresetModal) {
            loopPresetModal.addEventListener("click", function (evt) {
                if (evt.target === loopPresetModal) closeLoopPresetModal();
            });
        }
        var loopPresetImportBtn = document.getElementById("wf-loop-preset-import-btn");
        var loopPresetImportFile = document.getElementById("wf-loop-preset-import-file");
        if (loopPresetImportBtn && loopPresetImportFile) {
            loopPresetImportBtn.addEventListener("click", function () {
                if (!currentWorkflowId) {
                    snack("Select a workflow first", "error");
                    return;
                }
                loopPresetImportFile.click();
            });
            loopPresetImportFile.addEventListener("change", function () {
                if (!loopPresetImportFile.files || !loopPresetImportFile.files.length) return;
                importLoopPresetFile(loopPresetImportFile.files[0]);
                loopPresetImportFile.value = "";
            });
        }
        var loopPresetExportBtn = document.getElementById("wf-loop-preset-export-btn");
        if (loopPresetExportBtn) loopPresetExportBtn.addEventListener("click", exportCurrentLoopPreset);
        var loopPresetSaveBtn = document.getElementById("wf-loop-preset-save-btn");
        if (loopPresetSaveBtn) loopPresetSaveBtn.addEventListener("click", saveCurrentLoopAsPreset);

        // Generate Steps for existing workflow
        var genStepsBtn = document.getElementById("wf-generate-steps-btn");
        if (genStepsBtn) {
            genStepsBtn.addEventListener("click", function () {
                if (!currentWorkflowId) return;
                showInputModal({
                    title: "Add Steps from AI",
                    message: "Describe the outcome and AI will append generated steps to this workflow.",
                    placeholder: "Example: Open admin dashboard, export last 7 days of tickets, and attach the CSV to the run history.",
                    confirmLabel: "Generate",
                    onConfirm: function (instruction) {
                        if (!instruction || !instruction.trim()) {
                            snack("Please describe the steps to generate", "error");
                            return;
                        }
                        genStepsBtn.disabled = true;
                        api("POST", "/workflows/" + currentWorkflowId + "/generate-steps", { instruction: instruction.trim() })
                            .then(function () {
                                snack("Steps generated");
                                loadDetail(currentWorkflowId);
                            })
                            .catch(function (e) { snack(e.message || "Step generation failed", "error"); })
                            .finally(function () { genStepsBtn.disabled = false; });
                    }
                });
            });
        }

        var runPreviewModal = document.getElementById("wf-run-preview-modal");
        var runPreviewClose = document.getElementById("wf-run-preview-close");
        var runPreviewCancel = document.getElementById("wf-run-preview-cancel");
        var runPreviewConfirm = document.getElementById("wf-run-preview-confirm");
        if (runPreviewClose) runPreviewClose.addEventListener("click", closeWorkflowRunPreview);
        if (runPreviewCancel) runPreviewCancel.addEventListener("click", closeWorkflowRunPreview);
        if (runPreviewConfirm) runPreviewConfirm.addEventListener("click", confirmWorkflowRunPreview);
        if (runPreviewModal) {
            runPreviewModal.addEventListener("click", function (evt) {
                if (evt.target === runPreviewModal) closeWorkflowRunPreview();
            });
        }

        var waMediaPreviewModal = document.getElementById("wf-wa-media-preview-modal");
        var waMediaPreviewClose = document.getElementById("wf-wa-media-preview-close");
        if (waMediaPreviewClose) waMediaPreviewClose.addEventListener("click", closeWorkflowWhatsappMediaPreview);
        if (waMediaPreviewModal) {
            waMediaPreviewModal.addEventListener("click", function (evt) {
                if (evt.target === waMediaPreviewModal) closeWorkflowWhatsappMediaPreview();
            });
        }

        var waTicketModal = document.getElementById("wf-wa-ticket-modal");
        var waCloseBtn = document.getElementById("wf-wa-ticket-close");
        var waCancelBtn = document.getElementById("wf-wa-ticket-cancel");
        var waSaveBtn = document.getElementById("wf-wa-ticket-save");
        var waLoadOlderBtn = document.getElementById("wf-wa-ticket-load-older");
        if (waCloseBtn) waCloseBtn.addEventListener("click", closeWorkflowWhatsappTicketModal);
        if (waCancelBtn) waCancelBtn.addEventListener("click", closeWorkflowWhatsappTicketModal);
        if (waSaveBtn) waSaveBtn.addEventListener("click", submitWorkflowWhatsappTicketModal);
        if (waLoadOlderBtn) {
            waLoadOlderBtn.addEventListener("click", function () {
                loadWorkflowWhatsappTicketPreview("all_unticketed").catch(function (e) {
                    snack(e.message || "Could not load older WhatsApp messages", "error");
                });
            });
        }
        if (waTicketModal) {
            waTicketModal.addEventListener("click", function (evt) {
                if (evt.target === waTicketModal) closeWorkflowWhatsappTicketModal();
            });
        }

        loadWorkflowCliInspectorPrefs();
        bindWorkflowCliInspectorControls();
        setWorkflowCliInspectorTab(workflowCliInspectorTab, false);
        setWorkflowCliInspectorOpen(workflowCliInspectorOpen, false);
        setWorkflowStepModelsCalloutVisible(workflowStepModelsCalloutVisible, false);
        syncWorkflowCliAreaPresence({ reason: "init" });
        setWorkflowBoardPaneCollapsed(workflowBoardPaneCollapsed, false);
        bindWorkflowSplitResizer();
        window.addEventListener("resize", function () {
            syncLoopFeedPanelHeight();
            syncWorkflowCliLayoutHeight();
        });

        try {
            var storedWorkflowId = parseInt(localStorage.getItem("wf_last_selected"), 10);
            if (Number.isFinite(storedWorkflowId)) currentWorkflowId = storedWorkflowId;
        } catch (e) {}

        loadList();
        loadWorkflowBoards();
        if (typeof window.requestIdleCallback === "function") {
            window.requestIdleCallback(checkPresetsExist, { timeout: 1500 });
        } else {
            window.setTimeout(checkPresetsExist, 500);
        }
        connectWebSocket();
        // Start version polling as initial fallback until WebSocket connects
        startVersionPolling();
    }

    function loadWorkflowCliInspectorPrefs() {
        try {
            var openRaw = localStorage.getItem("wf_cli_inspector_open");
            if (openRaw === "0") workflowCliInspectorOpen = false;
            var tabRaw = (localStorage.getItem("wf_cli_inspector_tab") || "").trim();
            if (tabRaw === "session-thread" || tabRaw === "step-models") workflowCliInspectorTab = tabRaw;
            if (localStorage.getItem("wf_step_models_callout_visible") === "0") workflowStepModelsCalloutVisible = false;
            workflowBoardPaneCollapsed = localStorage.getItem("wf_board_panel_collapsed") === "1";
        } catch (e) {}
    }

    function setWorkflowCliInspectorTab(tab, persist) {
        tab = tab === "session-thread" ? "session-thread" : "step-models";
        workflowCliInspectorTab = tab;
        document.querySelectorAll(".wf-cli-inspector-tab").forEach(function (btn) {
            btn.classList.toggle("active", (btn.dataset.cliInspectorTab || "") === tab);
        });
        document.querySelectorAll(".wf-cli-inspector-pane").forEach(function (pane) {
            pane.classList.toggle("active", (pane.dataset.cliInspectorPane || "") === tab);
        });
        if (persist !== false) {
            try { localStorage.setItem("wf_cli_inspector_tab", tab); } catch (e) {}
        }
    }

    function setWorkflowCliInspectorOpen(open, persist) {
        workflowCliInspectorOpen = !!open;
        var workspace = document.getElementById("wf-cli-workspace");
        var toggle = document.getElementById("wf-cli-inspector-toggle");
        if (workspace) workspace.classList.toggle("wf-cli-workspace--inspector-collapsed", !workflowCliInspectorOpen);
        if (toggle) {
            toggle.setAttribute("aria-expanded", workflowCliInspectorOpen ? "true" : "false");
            toggle.setAttribute("aria-label", workflowCliInspectorOpen ? "Collapse inspector" : "Expand inspector");
            toggle.title = workflowCliInspectorOpen ? "Collapse inspector" : "Expand inspector";
        }
        if (persist !== false) {
            try { localStorage.setItem("wf_cli_inspector_open", workflowCliInspectorOpen ? "1" : "0"); } catch (e) {}
        }
        syncWorkflowCliLayoutHeight();
    }

    function toggleWorkflowCliInspector() {
        setWorkflowCliInspectorOpen(!workflowCliInspectorOpen);
    }

    function setWorkflowStepModelsCalloutVisible(visible, persist) {
        workflowStepModelsCalloutVisible = !!visible;
        var callout = document.getElementById("wf-cli-step-models-callout");
        if (callout) callout.classList.toggle("hidden", !workflowStepModelsCalloutVisible);
        if (persist !== false) {
            try { localStorage.setItem("wf_step_models_callout_visible", workflowStepModelsCalloutVisible ? "1" : "0"); } catch (e) {}
        }
    }

    function setWorkflowBoardPaneCollapsed(collapsed, persist) {
        workflowBoardPaneCollapsed = !!collapsed;
        var layout = document.getElementById("wf-split-layout");
        var reopenWrap = document.getElementById("wf-board-pane-reopen-wrap");
        var headerToggle = document.getElementById("wf-board-pane-toggle-header");
        if (layout) layout.classList.toggle("wf-board-panel-collapsed", workflowBoardPaneCollapsed);
        if (reopenWrap) reopenWrap.classList.toggle("hidden", !workflowBoardPaneCollapsed);
        if (headerToggle) {
            headerToggle.setAttribute("aria-label", workflowBoardPaneCollapsed ? "Expand board tickets" : "Collapse board tickets");
            headerToggle.title = workflowBoardPaneCollapsed ? "Expand board tickets" : "Collapse board tickets";
            headerToggle.classList.toggle("is-collapsed", workflowBoardPaneCollapsed);
        }
        document.querySelectorAll(".wf-board-pane-toggle").forEach(function (btn) {
            var collapsedNow = !!workflowBoardPaneCollapsed;
            btn.setAttribute("aria-label", collapsedNow ? "Expand board tickets" : "Collapse board tickets");
            btn.title = collapsedNow ? "Expand board tickets" : "Collapse board tickets";
            btn.classList.toggle("is-collapsed", collapsedNow);
        });
        if (persist !== false) {
            try { localStorage.setItem("wf_board_panel_collapsed", workflowBoardPaneCollapsed ? "1" : "0"); } catch (e) {}
        }
    }

    function toggleWorkflowBoardPaneCollapsed(forceValue) {
        if (typeof forceValue === "boolean") {
            setWorkflowBoardPaneCollapsed(forceValue);
            return;
        }
        setWorkflowBoardPaneCollapsed(!workflowBoardPaneCollapsed);
    }

    function bindWorkflowCliInspectorControls() {
        var toggle = document.getElementById("wf-cli-inspector-toggle");
        if (toggle && toggle.dataset.bound !== "1") {
            toggle.dataset.bound = "1";
            toggle.addEventListener("click", function () {
                toggleWorkflowCliInspector();
            });
        }
        document.querySelectorAll(".wf-cli-inspector-tab").forEach(function (btn) {
            if (btn.dataset.bound === "1") return;
            btn.dataset.bound = "1";
            btn.addEventListener("click", function () {
                setWorkflowCliInspectorTab(btn.dataset.cliInspectorTab || "step-models");
            });
        });
        var reopen = document.getElementById("wf-board-pane-reopen");
        if (reopen && reopen.dataset.bound !== "1") {
            reopen.dataset.bound = "1";
            reopen.addEventListener("click", function () {
                setWorkflowBoardPaneCollapsed(false);
            });
        }
        var headerToggle = document.getElementById("wf-board-pane-toggle-header");
        if (headerToggle && headerToggle.dataset.bound !== "1") {
            headerToggle.dataset.bound = "1";
            headerToggle.addEventListener("click", function () {
                toggleWorkflowBoardPaneCollapsed();
            });
        }
        var calloutClose = document.getElementById("wf-cli-step-models-callout-close");
        if (calloutClose && calloutClose.dataset.bound !== "1") {
            calloutClose.dataset.bound = "1";
            calloutClose.addEventListener("click", function () {
                setWorkflowStepModelsCalloutVisible(false);
            });
        }
    }

    function bindWorkflowSplitResizer() {
        var layout = document.getElementById("wf-split-layout");
        var resizer = document.getElementById("wf-split-resizer");
        if (!layout || !resizer) return;

        var storageKey = "wf_split_left_pct";
        var minPanePx = 280;

        function loadPct() {
            try {
                var saved = parseFloat(localStorage.getItem(storageKey));
                if (isFinite(saved) && saved >= 18 && saved <= 82) return saved;
            } catch (e) {}
            return 50;
        }

        function paneLimits() {
            var rect = layout.getBoundingClientRect();
            var resizerWidth = resizer.offsetWidth || 10;
            var available = Math.max(0, rect.width - resizerWidth);
            if (!available) return { minPct: 18, maxPct: 82 };
            var minPct = (minPanePx / available) * 100;
            var maxPct = 100 - minPct;
            return {
                minPct: Math.max(18, minPct),
                maxPct: Math.min(82, maxPct)
            };
        }

        function applyPct(pct, persist) {
            var limits = paneLimits();
            pct = Math.max(limits.minPct, Math.min(limits.maxPct, pct));
            layout.style.setProperty("--wf-split-left-width", pct + "%");
            if (persist !== false) {
                try { localStorage.setItem(storageKey, String(Math.round(pct * 10) / 10)); } catch (e) {}
            }
            return pct;
        }

        applyPct(loadPct(), false);

        var dragging = false;

        function pctFromClientX(clientX) {
            var rect = layout.getBoundingClientRect();
            var resizerWidth = resizer.offsetWidth || 10;
            var available = rect.width - resizerWidth;
            if (available <= 0) return loadPct();
            var leftWidth = clientX - rect.left;
            return (leftWidth / available) * 100;
        }

        function onPointerMove(evt) {
            if (!dragging) return;
            applyPct(pctFromClientX(evt.clientX));
        }

        function stopDrag() {
            if (!dragging) return;
            dragging = false;
            resizer.classList.remove("is-dragging");
            document.body.classList.remove("wf-split-dragging");
            window.removeEventListener("pointermove", onPointerMove);
            window.removeEventListener("pointerup", stopDrag);
            window.removeEventListener("pointercancel", stopDrag);
        }

        resizer.addEventListener("pointerdown", function (evt) {
            if (workflowBoardPaneCollapsed) return;
            if (evt.button !== 0) return;
            evt.preventDefault();
            dragging = true;
            resizer.classList.add("is-dragging");
            document.body.classList.add("wf-split-dragging");
            if (resizer.setPointerCapture) resizer.setPointerCapture(evt.pointerId);
            window.addEventListener("pointermove", onPointerMove);
            window.addEventListener("pointerup", stopDrag);
            window.addEventListener("pointercancel", stopDrag);
        });

        resizer.addEventListener("dblclick", function () {
            if (workflowBoardPaneCollapsed) return;
            applyPct(50);
        });

        resizer.addEventListener("keydown", function (evt) {
            if (workflowBoardPaneCollapsed) return;
            var step = evt.shiftKey ? 5 : 2;
            var current = loadPct();
            if (evt.key === "ArrowLeft") {
                evt.preventDefault();
                applyPct(current - step);
            } else if (evt.key === "ArrowRight") {
                evt.preventDefault();
                applyPct(current + step);
            } else if (evt.key === "Home") {
                evt.preventDefault();
                applyPct(paneLimits().minPct);
            } else if (evt.key === "End") {
                evt.preventDefault();
                applyPct(paneLimits().maxPct);
            }
        });

        window.addEventListener("resize", function () {
            applyPct(loadPct(), false);
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        setTimeout(init, 0);
    }
})();
