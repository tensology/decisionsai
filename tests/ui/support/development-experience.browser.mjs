// Runs production modules against deterministic snapshots. All mutations are
// mocked; this never starts an agent, modifies a real thread or loads a model.
export async function exerciseDevelopmentExperience(page, options = {}) {
    const base = options.base || 'http://127.0.0.1:8765';
    const check = (value, message) => { if (!value) throw new Error(message); };
    await page.goto(`${base}/robots.txt?experience-test=1`);
    await page.setContent(`<link rel="stylesheet" href="/static/development/styles.css">
        <link rel="stylesheet" href="/static/development/threads/styles.css">
        <style>body{margin:0;background:var(--studio-bg);color:var(--studio-text);font-family:var(--studio-sans);font-size:14px}
        #conversation{height:680px;overflow:auto;width:100%;padding:16px}#message-list{width:100%;max-width:800px;margin:auto}
        .hidden{display:none!important}</style>
        <div id="studio-empty"></div><main id="conversation"><div id="message-list"></div></main>
        <button id="thread-scroll-bottom" class="hidden" aria-label="Scroll to latest">Latest<span id="thread-scroll-bottom-dot" class="hidden"></span></button>
        <textarea id="test-draft" aria-label="Test draft"></textarea>
        <dialog id="thread-workflow-step-dialog"><form method="dialog"><button aria-label="Close step">Close</button>
        <span id="thread-workflow-step-position"></span><h2 id="thread-workflow-step-title"></h2>
        <div id="thread-workflow-step-meta"></div><p id="thread-workflow-step-reason"></p>
        <pre id="thread-workflow-step-instructions"></pre><pre id="thread-workflow-step-feedback"></pre></form></dialog>`);
    await page.evaluate(async () => {
        const {createThreadsTranscript} = await import('/static/development/threads/transcript/index.js?v=experience-test-' + Date.now());
        const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
        const run = {id:901, chat_id:77, workflow_id:44, status:'running', current_step_id:2,
            started_at:'2026-12-31T06:00:00Z', step_results:[{id:1,step_id:1,status:'passed',output:'Inspected the checkout.'}],
            recent_activity:[{step_id:2,message:'Running the checkout regression checks.'}]};
        const context = {workspaceMode:'chat', currentRun:run, currentWorkflowRun:run,
            currentWorkflow:{id:44,name:'Development',steps:[
                {id:1,name:'Inspect checkout behavior'},
                {id:2,name:'Implement the validation change and check the full checkout flow without truncating this step name',description:'Run the checkout regression suite.'},
                {id:3,name:'Verify acceptance criteria'},
            ]}, currentChat:{id:77,project_id:9,development:true,messages:[{role:'user',chat_row_id:100,content:'Fix checkout validation.'}],
                active_turn:{turn_id:100,events:[{event_id:'tool-a',step_id:2,event_type:'tool_completed',title:'Ran checkout checks',status:'completed',summary:'9 tests passed',metadata:{tool_name:'pytest'}}]},
                development_subagents:[{id:'worker-1',step_id:2,role:'Verifier',status:'running',current_action:'Checking the checkout behavior'}]},
            controlState:{interactions:[]},changeReview:{review_files:[{path:'app.py',additions:1,deletions:0}]}};
        window.experienceCalls = [];
        const actions = {escapeHtml:esc,workflowRunId:r=>r?.id,workflowStepList:w=>w.steps,
            isActiveAgentRun:r=>['running','queued','waiting','paused','initializing'].includes(r?.status),
            statusLabel:s=>s,actionLabel:a=>a,formatSeconds:s=>`${s}s`,bindConversationActions:()=>{},
            api:async(path,request)=>{window.experienceCalls.push({path,body:request?.body});return {};},
            resolveInteraction:async(token,action)=>window.experienceCalls.push({token,action}),
            openDiffDrawer:path=>window.experienceCalls.push({diff:path}),
            openFilePeek:(path,line)=>window.experienceCalls.push({file:path,line}),
            toast:message=>window.experienceCalls.push({toast:message})};
        window.experienceContext=context;
        window.experienceTranscript=createThreadsTranscript({context,actions,el:id=>document.getElementById(id)});
        window.experienceRender=()=>window.experienceTranscript.renderConversation(context.currentChat,{preserveReadingPosition:true});
        window.experienceRender();
    });
    const rail = page.locator('[data-workflow-runner="live"] [data-exec-rail]');
    check(await rail.count() === 1, 'Running workflow has one execution disclosure');
    check(await page.locator('.active-turn [data-exec-rail]').count() === 0, 'Duplicate live execution disclosure');
    check(await page.locator('.ag-steps-card').count() === 0, 'Duplicate thread checklist');
    check(await page.locator('.wf-vstep.status-done').count() === 1, 'Receipt-backed step is completed');
    check(await page.locator('.wf-vstep.status-pending').count() === 1, 'Untouched step stays pending');
    check(await page.locator('.wf-vstep.is-current .wf-step-evidence').count() === 1, 'Tool evidence belongs to the step');
    check(await page.locator('.wf-vstep.is-current [data-swarm-lane]').count() === 1, 'Worker belongs to the step');
    await page.getByRole('button',{name:'Loop',exact:true}).click();
    check(await page.locator('.thread-workflow-runner').getAttribute('data-view') === 'loop', 'Loop switch failed');
    await page.evaluate(() => window.experienceRender());
    check(await page.locator('.thread-workflow-runner').getAttribute('data-view') === 'loop', 'Loop choice lost on update');
    await page.getByRole('button',{name:'List',exact:true}).click();
    await page.locator('.wf-vstep-btn').nth(1).click();
    check(await page.locator('#thread-workflow-step-dialog').isVisible(), 'Step details did not open');
    await page.keyboard.press('Escape');
    check(!await page.locator('#thread-workflow-step-dialog').isVisible(), 'Escape did not close step dialog');
    check(await page.locator('.wf-vstep-btn').nth(1).evaluate(e => e === document.activeElement), 'Step focus did not return');
    await page.locator('[data-swarm-steer-toggle]').click();
    await page.locator('[data-swarm-steer-form] input').fill('Check the empty basket too.');
    await page.evaluate(() => experienceRender());
    check(await page.locator('[data-swarm-steer-form] input').inputValue()==='Check the empty basket too.','Worker draft lost on update');
    check(await page.locator('[data-swarm-steer-form] input').evaluate(e=>e===document.activeElement),'Worker draft focus lost on update');
    await page.locator('[data-swarm-steer-form] button').click();
    check(await page.evaluate(() => experienceCalls.some(c=>c.body?.guidance === 'Check the empty basket too.')), 'Worker guidance not acknowledged');
    await page.evaluate(() => {
        experienceContext.currentRun.status='waiting';
        experienceContext.currentRun.waiting_prompt='Approve the provider for the checkout check.';
        experienceContext.controlState.interactions=[{run_id:901,token:'gate-1',kind:'provider_preflight',allowed_actions:['approve','stop']}];
        experienceRender();
    });
    await page.getByRole('button',{name:'Approve and continue',exact:true}).click();
    check(await page.evaluate(() => experienceCalls.filter(c=>c.token==='gate-1').length === 1), 'Approval submitted more than once');
    await page.evaluate(() => {
        experienceContext.controlState.interactions=[];
        experienceContext.currentRun.status='cancelled';
        experienceContext.currentRun.completed_at='2026-12-31T06:02:00Z';
        experienceRender();
    });
    check(await page.locator('[data-execution-status="stopped"]').count() === 1, 'Stopped run mislabeled');
    check(await page.locator('.wf-vstep.status-done').count() === 1, 'Stop falsely marked untouched steps done');
    check((await page.locator('.execution-recovery').innerText()).includes('Not confirmed'), 'Unfinished work missing');
    await page.evaluate(() => {
        const run=experienceContext.currentRun;
        run.status='completed';run.step_results=[1,2,3].map(step_id=>({step_id,status:'passed',output:'Recorded check output'}));
        experienceContext.currentChat.development_subagents=[];
        experienceRender();
    });
    const done = page.locator('[data-execution-status="done"]');
    check(await done.count() === 1, 'Completed run missing');
    check(!await done.evaluate(e=>e.open), 'Automatic completed disclosure did not collapse');
    await done.locator(':scope > summary').click();
    await page.evaluate(() => experienceRender());
    check(await done.evaluate(e=>e.open), 'User expansion lost on refresh');
    await page.evaluate(() => {experienceContext.currentRun.verification={passed:false};experienceRender();});
    check(await page.locator('[data-execution-status="partial"]').count() === 1, 'Failed verification reported as completed');
    const reports = [];
    await page.evaluate(() => { experienceContext.currentRun.step_results=[{step_id:1,status:'passed'}]; experienceContext.currentChat.development_subagents=[{id:'worker-1',step_id:2,role:'Verifier',status:'running',current_action:'Checking the checkout behavior'}]; });
    for (const width of [390,768,1280,1440]) {
        await page.setViewportSize({width,height:1000});
        await page.evaluate(() => {experienceContext.currentRun.status='running';experienceContext.currentRun.verification={};experienceRender();});
        check(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth), `Horizontal overflow at ${width}`);
        if (options.evidence) await page.screenshot({path:`${options.evidence}/execution-${width}.png`});
        reports.push({width,overflow:false});
    }
    await page.evaluate(() => {
        experienceContext.currentRun={status:'completed',direct:true};experienceContext.currentWorkflow=null;experienceContext.currentWorkflowRun=null;
        experienceContext.currentChat.active_turn=null;
        experienceContext.currentChat.messages.push({role:'assistant',chat_row_id:100,content:'Changed `app.py` and inspected `lib/validation.py:42`. Preview `assets/missing.mp4`.'});
        experienceRender();
    });
    await page.locator('[data-file-peek-path="app.py"]').first().click();
    await page.locator('[data-file-peek-path="lib/validation.py"]').first().click();
    check(await page.evaluate(()=>experienceCalls.some(c=>c.diff==='app.py') && experienceCalls.some(c=>c.file==='lib/validation.py' && c.line===42)), 'File/diff navigation lost context');
    await page.route('**/api/projects/9/files/media?*', route=>route.fulfill({status:404,body:'File missing'}));
    const media = page.locator('[data-media-preview-path="assets/missing.mp4"]').first();
    await media.click();
    const modal=page.locator('dialog.visual-receipt-lightbox');
    await modal.locator('.media-preview-error:not(.hidden)').waitFor();
    check(await modal.locator('video').evaluate(e=>e.paused), 'Preview unexpectedly autoplayed');
    await modal.getByRole('button',{name:'Close preview'}).focus();
    await page.keyboard.press('Tab');
    check(await modal.evaluate(e=>e.contains(document.activeElement)), 'Modal focus escaped');
    await page.keyboard.press('Escape');
    await modal.waitFor({state:'detached'});
    check(await modal.count()===0,'Media did not close');
    check(await media.evaluate(e=>e===document.activeElement),'Media focus did not return');
    await page.locator('#test-draft').fill('Keep typing e d G');
    await page.keyboard.press('End');
    check(await page.locator('#test-draft').inputValue()==='Keep typing e d G','Shortcuts damaged draft');
    return {checks:'execution ownership, attempts, stop, approval, workers, live/history, view persistence, file/diff, media errors, keyboard',viewports:reports};
}
