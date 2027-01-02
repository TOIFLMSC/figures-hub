const cases = [...document.querySelectorAll('.case')];
const filter = document.querySelector('#filter');
const search = document.querySelector('#search');
const undecided = document.querySelector('#undecided');
const connection = document.querySelector('#connection');
const apiNamespace = typeof reviewApiNamespace === 'string' ? reviewApiNamespace : '';
const familyService = typeof reviewFamily === 'undefined' ? null : reviewFamily;
const isFamily = id => Boolean(familyService && caseById(id)?.dataset.reviewSource === 'family');
const storeKey = 'figures-hub-review-v2' + (apiNamespace ? '-' + apiNamespace : '');
const conflictKey = storeKey + '-conflicts';
const draftPrefix=storeKey+'-draft:';
const conflictPrefix=conflictKey+':';
const familyDraftPrefix=storeKey+'-family-draft:';
const familyConflictPrefix=storeKey+'-family-conflicts:';
const prefixFor = (id, draft) => isFamily(id) ? (draft ? familyDraftPrefix : familyConflictPrefix) : (draft ? draftPrefix : conflictPrefix);
const instanceId=globalThis.crypto?.randomUUID?.()||String(Date.now())+'-'+Math.random();
const activeKey = storeKey + (familyService ? '-unified' : '') + '-active-case';
const queuePrevious = document.querySelector('#queue-previous');
const queueNext = document.querySelector('#queue-next');
const headers = {'Content-Type': 'application/json', 'X-Review-Token': reviewToken};
let local = {};
try { local = JSON.parse(localStorage.getItem(storeKey) || '{}') || {}; } catch {}
const legacyDrafts={...local};let legacyMigrated=false;
let durableDrafts = new Set(Object.entries(local).filter(([,value])=>value?.decision).map(([id])=>id));
let conflicts = {};
try { conflicts = JSON.parse(localStorage.getItem(conflictKey) || '{}') || {}; } catch {}
let draftEntries=new Map();const unsavedDrafts=new Set();
function pullDrafts(){
    const entries=new Map();
    try{
        for(let i=0;i<localStorage.length;i++){
            const key=localStorage.key(i);if(!key)continue;if(key.startsWith(draftPrefix)||familyService&&key.startsWith(familyDraftPrefix)){
                const value=JSON.parse(localStorage.getItem(key));if(!value?.id||!value.answer)continue;
                if (familyService && !key.startsWith(prefixFor(value.id,true))) continue;
                if(!entries.has(value.id))entries.set(value.id,[]);entries.get(value.id).push({key,...value});
            }else if(key.startsWith(conflictPrefix)||familyService&&key.startsWith(familyConflictPrefix)){
                const prefix=key.startsWith(conflictPrefix)?conflictPrefix:familyConflictPrefix;
                const id=key.slice(prefix.length);
                if (!familyService || prefixFor(id,false)===prefix) conflicts[id]=JSON.parse(localStorage.getItem(key));
            }
        }
    }catch{}
    draftEntries=entries;
    for(const [id,values] of entries){
        if(unsavedDrafts.has(id))continue;
        values.sort((a,b)=>a.at-b.at);
        const latest=values.findLast(value=>value.answer.decision)||values.at(-1);
        local[id]=latest.answer;
        if(latest.answer.decision)durableDrafts.add(id);else durableDrafts.delete(id);
    }
}
let confirmed = {};
let stateLoaded = false;
const availableServices = new Set();
let syncing = false;
let again = false;
let decisionLockUntil = 0;
let decisionUnlockTimer;
let activeId = '';
try { activeId = localStorage.getItem(activeKey) || ''; } catch {}
const requestedCase=new URL(location.href).searchParams.get('case');
const sampleIds=new Set((new URL(location.href).searchParams.get('sample')||'').split(',').filter(id=>/^N-[\w-]+$/.test(id)));
let sampleOption=null;
if(sampleIds.size){
    sampleOption=document.createElement('option');sampleOption.value='sample';sampleOption.textContent=`Контрольная выборка (${sampleIds.size})`;
    filter.prepend(sampleOption);filter.value='sample';
    if(!sampleIds.has(activeId))activeId=cases.find(card=>sampleIds.has(card.dataset.id)&&card.dataset.archived!=='true')?.dataset.id||'';
}
let explicitTarget='';
if (requestedCase && cases.some(card=>card.dataset.id===requestedCase)) explicitTarget=activeId=requestedCase;
// Unified reports load ordinary comparisons from the first queue response.
else if (familyService?.live_controls && !sampleIds.size && /^[\w-]+$/.test(requestedCase || '')) activeId=requestedCase;
const requestedReview=new URL(location.href).searchParams.get('review');
if (requestedReview && /^\d+$/.test(requestedReview)) {
    const current=cases.findLast(card=>card.dataset.kind==='nsfw' && card.dataset.archived!=='true' && card.dataset.id.startsWith(`N-${requestedReview}-`));
    if (current) explicitTarget=activeId=current.dataset.id;
}
let visibleCases = [];
let archived = new Set(cases.filter(card=>card.dataset.archived==='true').map(card=>card.dataset.id));
let lastQueueRefresh = -Infinity;
let lastStateRefresh = -Infinity;
let queueRefreshing = false;
let refreshAgain = false;
let photoGeneration = 0;
let savingPhotos = false;
const refreshingPhotos = new Set();
const submittedPhotos = new Set();
let photoStatus = '';
const order = new Map(cases.map((card, index) => [card.dataset.id, index]));
const searchText = new Map(cases.map(card => [card, card.textContent.toLowerCase()]));
const initializedCases = new WeakSet();
let shownCard = null;
const caseById = id => cases[order.get(id)];
pullDrafts();
const pilotPage=typeof reviewPilot!=='undefined'&&reviewPilot;
const pilotIds=typeof reviewPilotIds==='undefined' ? order : new Set(reviewPilotIds);
const signedIds=new Set(familyService?.signed_ids || []);
for(const card of cases) {
    if(card.dataset.signedPilot==='true')signedIds.add(card.dataset.id);
    if(signedIds.has(card.dataset.id) || card.dataset.nightlyControl==='true') {
        protectSignedCard(card, card.dataset.nightlyControl==='true' ? [card.dataset.id] : []);
        searchText.set(card,card.textContent.toLowerCase());
    }
}
const liveControls=Boolean(familyService?.live_controls);
const versionedQuestions=liveControls||(typeof reviewQuestionsEnabled!=='undefined'&&reviewQuestionsEnabled);
let questionsLoaded = !versionedQuestions;
let deferred = new Set();
function availableCard(card) {
    const id = card.dataset.id;
    return card.dataset.step !== 'waiting' && !archived.has(id) && !refreshingPhotos.has(id)
        && (isFamily(id) || questionsLoaded)
        && (!familyService || availableServices.has(isFamily(id)));
}
const priorityLabels=['Репост','Избранное','Мои интересы'];
const priorityOf=card=>Number(card.dataset.priority ?? 3);
const priorityOption=filter.querySelector('option[value="priority"]');

function store(id) {
    if(!id)return true;
    try {
        localStorage.setItem(prefixFor(id,true)+id+':'+instanceId, JSON.stringify({id,answer:local[id],at:Date.now()}));
        unsavedDrafts.delete(id);if(local[id]?.decision)durableDrafts.add(id);else durableDrafts.delete(id);
    } catch { unsavedDrafts.add(id);durableDrafts.delete(id);return false; }
    return true;
}

function saveConflict(id,draft){
    conflicts[id]=draft;
    try{localStorage.setItem(prefixFor(id,false)+id,JSON.stringify(draft));}catch{}
}

function retireManualDraft(id,draft){
    saveConflict(id,draft);
    for(const entry of draftEntries.get(id)||[]){
        if(entry.answer.manual_revision===draft.manual_revision&&entry.answer.question_revision===draft.question_revision){
            try{localStorage.removeItem(entry.key);}catch{}
        }
    }
    local[id]={decision:'',note:draft.note||''};
    store(id);
}

function migrateLegacy(){
    if(legacyMigrated)return;legacyMigrated=true;
    for(const [id,draft] of Object.entries(legacyDrafts))if(!confirmed[id]&&!draftEntries.has(id)&&!unsavedDrafts.has(id)&&local[id]===draft)store(id);
}

function acceptServer(id, answer) {
    const draft = local[id];
    if (draft && ((draft.decision && draft.decision !== answer.decision) || (draft.note && draft.note !== answer.note))) {
        saveConflict(id,draft);
    }
    for(const entry of draftEntries.get(id)||[]){
        if(entry.answer.decision===answer.decision&&(entry.answer.note||'')===answer.note){try{localStorage.removeItem(entry.key);}catch{}}
        else if(entry.answer.decision || entry.answer.note && entry.answer.note!==answer.note)saveConflict(id,entry.answer);
    }
    durableDrafts.delete(id);unsavedDrafts.delete(id);
    local[id] = {decision: answer.decision, note: answer.note};
}

function lockDecisionButtons() {
    decisionLockUntil = performance.now() + 250;
    clearTimeout(decisionUnlockTimer);
    decisionUnlockTimer = setTimeout(render, 260);
}

function render() {
    let saved = 0, applied = 0, awaiting = 0, sending = 0;
    let priorityCount = 0, total = 0;
    const previousActive = caseById(activeId);
    const justSaved = shownCard === previousActive && previousActive?.dataset.decided === 'false' && Boolean(confirmed[activeId]);
    if (justSaved) lockDecisionButtons();
    visibleCases = [];
    const query = search.value.trim().toLowerCase();
    for (const card of cases) {
        const id = card.dataset.id;
        const server = confirmed[id];
        const available = availableCard(card);
        if (!available && !server && !refreshingPhotos.has(id)) continue;
        total++;
        const draft = local[id];
        if (server) {
            saved++;
            if (server.status === 'applied') applied++;
            else awaiting++;
        } else if (draft?.decision) sending++;
        if (!available) continue;
        if (undecided.checked && (server || durableDrafts.has(id) && !card.dataset.step)) continue;
        const priority=priorityOf(card)<2;
        if(priority)priorityCount++;
        if (stateLoaded && searchText.get(card).includes(query)
            && (filter.value === 'all' || filter.value === card.dataset.kind
                || (filter.value === 'priority' && priority)
                || (filter.value === 'sample' && sampleIds.has(id)))) visibleCases.push(card);
    }
    const priorityText=`Приоритетные (${priorityCount})`;
    if(priorityOption.textContent!==priorityText)priorityOption.textContent=priorityText;
    visibleCases.sort((a,b)=>Number(b.dataset.nightlyControl==='true')-Number(a.dataset.nightlyControl==='true')
        ||priorityOf(a)-priorityOf(b));
    const previousShown = shownCard;
    // A state response can arrive before the queue validates the selected card.
    const pendingTarget = queueRefreshing && !questionsLoaded && activeId && !isFamily(activeId);
    if (stateLoaded && !pendingTarget && !visibleCases.some(card => card.dataset.id === activeId)) {
        const afterPhotos = refreshingPhotos.has(activeId) || (!activeId && refreshingPhotos.size);
        const candidates = afterPhotos ? visibleCases.filter(card => !confirmed[card.dataset.id]) : visibleCases;
        const next=previousActive && candidates.find(card=>priorityOf(card)<priorityOf(previousActive) ||
            priorityOf(card)===priorityOf(previousActive) && order.get(card.dataset.id)>order.get(activeId));
        activeId = (next || candidates[0])?.dataset.id || '';
    } else if (justSaved && !conflicts[activeId]) {
        const remaining = visibleCases.filter(card => !confirmed[card.dataset.id]);
        const next=remaining.find(card=>priorityOf(card)<priorityOf(previousActive) ||
            priorityOf(card)===priorityOf(previousActive) && order.get(card.dataset.id)>order.get(activeId));
        activeId = (next || remaining[0])?.dataset.id || activeId;
    }
    try { localStorage.setItem(activeKey, activeId); } catch {}
    const activeCard = visibleCases.find(card => card.dataset.id === activeId) || null;
    if (shownCard && shownCard !== activeCard) shownCard.hidden = true;
    shownCard = activeCard;
    if (shownCard) {
        if (!initializedCases.has(shownCard)) {
            initializeCase(shownCard);
            shownCard.querySelectorAll('article').forEach(initializeGallery);
            placeSharedAlbum(shownCard);
            initializedCases.add(shownCard);
        }
        renderActiveCard(shownCard);
        shownCard.hidden = false;
    }
    const cursor = visibleCases.findIndex(card => card.dataset.id === activeId);
    queuePrevious.disabled = cursor <= 0;
    queueNext.disabled = cursor < 0 || cursor >= visibleCases.length - 1;
    document.querySelector('#visible').textContent = cursor < 0 ? 'Нет групп' : `Группа ${cursor + 1} из ${visibleCases.length}`;
    const empty = document.querySelector('#empty-queue');
    empty.hidden = !stateLoaded || cursor >= 0;
    if (!empty.hidden) {
        empty.querySelector('h2').textContent = photoStatus || 'Нет групп для просмотра';
        empty.querySelector('p').hidden = Boolean(photoStatus);
    }
    const archiveCount = [...archived].filter(id => !deferred.has(id) && !confirmed[id]).length;
    const disagreements = cases.filter(card => confirmed[card.dataset.id] && conflicts[card.dataset.id]?.decision && conflicts[card.dataset.id].decision !== confirmed[card.dataset.id].decision).length;
    const progressText = familyService ? '' : ` · применено ${applied} · на сверке ${awaiting}`;
    document.querySelector('#selection').textContent = stateLoaded ? `Сохранено ${saved} из ${total}${progressText}${sending ? ' · отправляется '+sending : ''}${archiveCount ? ' · в архиве '+archiveCount : ''}${disagreements ? ' · расхождений с черновиками '+disagreements : ''}` : 'Загружаю решения…';
    const progress = document.querySelector('#review-progress');
    progress.max = Math.max(1,total);
    progress.value = saved;
    if (previousShown && previousShown !== shownCard) {
        if (dialog.open) dialog.close();
        const grid = shownCard?.querySelector('.cards');
        if(grid)grid.scrollTop=0;
    }
}

function renderActiveCard(card) {
    const id = card.dataset.id;
    const badge=card.querySelector('.review-priority');
    const label=priorityLabels[priorityOf(card)] || '';
    if(badge.textContent!==label)badge.textContent=label;
    badge.hidden=!label;
    if (card.dataset.step === 'photos' || card.dataset.step === 'waiting') return;
    const server = confirmed[id], draft = local[id];
    const select = card.querySelector('.decision');
    const comment = card.querySelector('.comment');
    const status = card.querySelector('.review-status');
    if (server) {
        select.value = server.decision;
        comment.value = server.note;
        select.disabled = comment.disabled = true;
        status.textContent = server.detail || 'Сохранено';
        if (conflicts[id]?.decision && conflicts[id].decision !== server.decision) {
            const choice = [...select.options].find(o => o.value === conflicts[id].decision)?.textContent;
            status.textContent += ` В другой вкладке был выбран другой ответ: ${choice || conflicts[id].decision}. ${conflicts[id].note || ''}`;
        } else if (conflicts[id]?.note && conflicts[id].note !== server.note) {
            status.textContent += ' Черновик комментария: ' + conflicts[id].note;
        }
    } else if (draft?.decision) {
        select.value = draft.decision;
        comment.value = draft.note || '';
        select.disabled = comment.disabled = true;
        status.textContent = 'Сохраняется…';
    } else {
        select.disabled = comment.disabled = versionedQuestions&&!isFamily(id)&&!card.dataset.questionRevision;
        status.textContent = select.disabled?'Проверяем актуальность карточки…':'';
    }
    card.dataset.decided = String(Boolean(server));
    for (const action of card.querySelectorAll('.decision-action')) {
        action.disabled = select.disabled || performance.now() < decisionLockUntil;
        action.setAttribute('aria-pressed', String(action.dataset.choice === select.value));
    }
}

function moveCase(direction) {
    const index = visibleCases.findIndex(card => card.dataset.id === activeId);
    const next = visibleCases[index + direction];
    if (!next) return;
    activeId = next.dataset.id;
    window.scrollTo(0, 0);
    render();
}

async function request(path, body, family=false) {
    const namespace = family ? 'family' : apiNamespace;
    const apiPath = namespace ? path.replace(/^\/api\//, '/api/' + namespace + '/') : path;
    const response = await fetch((family ? familyService.endpoint : reviewEndpoint) + apiPath, {
        method: body === undefined ? 'GET' : 'POST',
        headers: family ? {...headers, 'X-Review-Token':familyService.token} : headers,
        cache: 'no-store',
        ...(body === undefined ? {} : {body: JSON.stringify(body)}),
        // Building the main comparison list can take longer than a state or save request.
        signal: AbortSignal.timeout(!family && body === undefined && path.startsWith('/api/queue?') ? 30000 : 12000),
    });
    if (!response.ok) throw Object.assign(new Error(`Локальный сервис: ${response.status}`), {status:response.status});
    return response.json();
}

async function syncService(family, refresh) {
    const cards=cases.filter(card=>isFamily(card.dataset.id)===family);
    if (!cards.length && !liveControls) return;
    if (refresh) {
        const ids = cards.map(card=>card.dataset.id).join(',');
        const scope = !family && liveControls && ids.length<12000 ? '?ids='+encodeURIComponent(ids) : '';
        const state=await request('/api/state'+scope,undefined,family);
        availableServices.add(family);
        if (family) Object.assign(confirmed,state);
        for (const card of cards) {
            const id=card.dataset.id;
            if (state[id]) confirmed[id]=state[id];
        }
    }
    const pending={};
    for (const card of cards) {
        const id=card.dataset.id;
        if (confirmed[id]) acceptServer(id,confirmed[id]);
        else if (local[id]?.decision && availableCard(card) && card.dataset.step !== 'photos' &&
                 (family||!versionedQuestions||local[id].question_revision===card.dataset.questionRevision
                  &&card.dataset.questionRevision)) pending[id]=local[id];
    }
    if (!Object.keys(pending).length) return;
    const submit=async ()=>{
        // A second tab may have committed this draft while we waited for the journal.
        const state=await request('/api/state',undefined,family);
        for (const id of Object.keys(pending)) {
            if (!state[id]) continue;
            confirmed[id]=state[id];
            acceptServer(id,state[id]);
            delete pending[id];
        }
        if (!Object.keys(pending).length) return;
        let saved;
        try {
            saved=await request('/api/decisions?ack=1',pending,family);
        } catch(error) {
            if(family||!error.message.endsWith('409'))throw error;
            saved={};
            for(const [id,draft] of Object.entries(pending)){
                try {Object.assign(saved,await request('/api/decisions?ack=1',{[id]:draft}));}
                catch(failure){
                    if(!failure.message.endsWith('409')||!(draft.manual_revision||draft.question_revision))throw failure;
                    retireManualDraft(id,draft);
                    lastQueueRefresh=-Infinity;
                }
            }
        }
        for (const id of Object.keys(pending)) {
            if (!saved[id]) continue;
            confirmed[id]=saved[id];
            acceptServer(id,saved[id]);
        }
    };
    if (navigator.locks) await navigator.locks.request(storeKey+(family?'-family':'')+'-submit',submit);
    else await submit();
}

async function sync() {
    if (syncing) { again = true; return; }
    syncing = true;
    try {
        pullDrafts();
        if (familyService) {
            const refresh=performance.now()-lastStateRefresh>5000;
            const outcomes=await Promise.allSettled([syncService(false,refresh),syncService(true,refresh)]);
            stateLoaded=!cases.length || availableServices.size>0;
            if (outcomes.some(outcome=>outcome.status==='rejected')) {
                lastStateRefresh=-Infinity;
                if (performance.now()-lastQueueRefresh>15000) refreshQueue();
                throw new Error('Один из журналов сверки временно недоступен');
            }
            if (refresh) lastStateRefresh=performance.now();
        } else if(lastStateRefresh===-Infinity){confirmed=await request('/api/state');stateLoaded=true;lastStateRefresh=performance.now();}
        migrateLegacy();
        if (explicitTarget && activeId===explicitTarget && confirmed[explicitTarget] && !archived.has(explicitTarget)) {
            undecided.checked=false;
            cases.find(card=>card.dataset.id===explicitTarget).dataset.decided='true';
        }
        explicitTarget='';
        if (!familyService && versionedQuestions) {
            const refresh=performance.now()-lastStateRefresh>=5000;
            await syncService(false,refresh);
            if(refresh)lastStateRefresh=performance.now();
        } else if (!familyService) {
            const pending = {};
            for (const card of cases) {
                const id = card.dataset.id;
                if (confirmed[id]) acceptServer(id, confirmed[id]);
                else if (local[id]?.decision && !archived.has(id)) pending[id] = local[id];
            }
            if (Object.keys(pending).length) {
                try { Object.assign(confirmed,await request('/api/decisions?ack=1', pending)); }
                catch(error) { confirmed=await request('/api/state');lastStateRefresh=performance.now();throw error; }
            } else if(performance.now()-lastStateRefresh>5000){confirmed=await request('/api/state');lastStateRefresh=performance.now();}
            for (const [id, answer] of Object.entries(confirmed)) acceptServer(id, answer);
        }
        connection.textContent = '● Подключено. Решения сохраняются в базе автоматически.';
        connection.dataset.online = 'true';
        if (performance.now() - lastQueueRefresh > 15000) refreshQueue();
    } catch (error) {
        connection.textContent = familyService && stateLoaded
            ? 'Один из журналов временно недоступен. Доступные карточки можно сверять. Повторяем отправку.'
            : 'Не удалось связаться с локальным сервисом. Ответы сохранены в браузере, повторяем отправку. Не закрывай страницу до подтверждения.';
        connection.dataset.online = 'false';
    } finally {
        syncing = false;
        render();
        if (again) { again = false; sync(); }
    }
}

async function refreshQueue(){
    if(queueRefreshing)return;
    queueRefreshing=true;
    try{
        const main=versionedQuestions ? refreshControls() : request('/api/queue?offset=' + (pilotPage?100000:cases.length)).then(appendQueue);
        const families=familyService && request('/api/queue?offset='+familyService.offset,undefined,true).then(incoming=>{
            appendQueue({cases:incoming.cases,priorities:incoming.priorities},true);
            familyService.offset+=incoming.cases.length;
        });
        const outcomes=await Promise.allSettled([main,families]);
        if (outcomes.some(outcome=>outcome.status==='rejected')) throw new Error('Не удалось обновить очередь');
        lastQueueRefresh=performance.now();
    }
    catch{if (connection.dataset.online==='true')connection.textContent='● Решения сохраняются. Обновление новых групп будет повторено.';}
    finally{
        queueRefreshing=false;
        if(refreshAgain){
            refreshAgain=false;
            refreshQueue();
        }
        render();
    }
}

function updatePhotoAdvice(card, fresh) {
    const hints = new Map([...fresh.querySelectorAll('.photo-choice')].map(row =>
        [row.dataset.frame, row.querySelector('.photo-advice')?.textContent || '']));
    for (const row of card.querySelectorAll('.photo-choice')) {
        const hint = row.querySelector('.photo-advice');
        const text = hints.get(row.dataset.frame) || '';
        if (hint && hint.textContent !== text) {
            hint.textContent = text;
            hint.hidden = !text;
        }
    }
}

function protectSignedCard(card, controls) {
    if (signedIds.has(card.dataset.id) || controls.includes(card.dataset.id)) {
        for (const hint of card.querySelectorAll('[data-package-hint]')) hint.remove();
        for (const label of card.querySelectorAll('[data-package-label]')) {
            label.replaceWith(document.createTextNode(label.dataset.packageLabel+' · Комплектация не указана'));
        }
    }
    if (!signedIds.has(card.dataset.id) || controls.includes(card.dataset.id)) return;
    card.dataset.signedPilot='true';
    card.querySelector('option[value="choice"]')?.remove();
    for (const hint of card.querySelectorAll('.photo-advice')) {
        hint.textContent='';
        hint.hidden=true;
    }
}

async function refreshControls(){
    const generation = photoGeneration;
    const known=cases.filter(card=>!isFamily(card.dataset.id)).map(card=>card.dataset.id);
    for(const card of cases)if(card.dataset.manualRevision)known.push(card.dataset.id+'@'+card.dataset.manualRevision);
    // Request fresh HTML for photo forms even if the next step is a plain comparison.
    for(const card of cases){
        if (isFamily(card.dataset.id)) continue;
        if (refreshingPhotos.has(card.dataset.id) || ['photos','waiting'].includes(card.dataset.step))
            known.push(card.dataset.id+'#refresh');
        else if (card.dataset.questionRevision) known.push(card.dataset.id+'#'+card.dataset.questionRevision);
    }
    const mode=liveControls?'nightly':'questions';
    const incoming=await request('/api/queue?controls='+mode+'&versioned=1&known='+encodeURIComponent(known.join(',')));
    if (generation !== photoGeneration || savingPhotos) return;
    if(pilotPage&&!liveControls)incoming.cases=incoming.cases.filter(entry=>pilotIds.has(entry.id));
    if (!Array.isArray(incoming.controls)) throw new Error('Нет списка действующих контрольных карточек');
    const active=new Set(incoming.controls);
    for(const id of active) {
        const card=caseById(id);
        if(card)protectSignedCard(card, incoming.controls);
    }
    const manual=new Set(incoming.manual||[]);
    const retired=cases.filter(card=>(card.dataset.nightlyControl==='true'||card.dataset.manualReview==='true')
        && !card.dataset.signedPilot && !active.has(card.dataset.id) && !manual.has(card.dataset.id)
        && !incoming.question_revisions?.[card.dataset.id] && !confirmed[card.dataset.id]).map(card=>card.dataset.id);
    for(const entry of incoming.cases){
        const old=caseById(entry.id);
        if(!old||confirmed[entry.id]||old.dataset.signedPilot&&!active.has(entry.id)
            && !old.dataset.step&&!entry.html.includes('data-step='))continue;
        const sameQuestion=old.dataset.questionRevision===incoming.question_revisions?.[entry.id];
        const sameManual=old.dataset.signedPilot==='true' ||
            (old.dataset.manualRevision||'')===(incoming.manual_revisions?.[entry.id]||'');
        if(sameQuestion && sameManual && !['photos','waiting'].includes(old.dataset.step))continue;
        const template=document.createElement('template');
        template.innerHTML=entry.html;
        const fresh=template.content.firstElementChild;
        if(!fresh?.classList.contains('case')||fresh.dataset.id!==entry.id)throw new Error('Карточка сверки изменилась');
        protectSignedCard(fresh, incoming.controls);
        if(sameQuestion && sameManual && old.dataset.step==='photos' && fresh.dataset.step==='photos'
            && !submittedPhotos.has(entry.id)
            && !archived.has(entry.id)){
            updatePhotoAdvice(old,fresh);
            continue;
        }
        old.replaceWith(fresh);
        cases[order.get(entry.id)]=fresh;
        searchText.delete(old);
        searchText.set(fresh,fresh.textContent.toLowerCase());
    }
    questionsLoaded = true;
    refreshingPhotos.clear();
    submittedPhotos.clear();
    photoStatus = '';
    appendQueue({...incoming,archived:[...incoming.archived,...retired]});
    for(const id of Object.keys(incoming.question_revisions||{})) {
        const card=caseById(id);
        if(!card)continue;
        const questionRevision=incoming.question_revisions[id];
        if(local[id]?.decision&&local[id].question_revision!==questionRevision&&!confirmed[id]){
            retireManualDraft(id,local[id]);
        }
        card.dataset.questionRevision=questionRevision;
        if(card.dataset.signedPilot && !active.has(id))continue;
        card.dataset.nightlyControl=String(active.has(id));
        card.dataset.manualReview=String(manual.has(id));
        const revision=incoming.manual_revisions?.[id]||'';
        if(local[id]?.manual_revision&&local[id].manual_revision!==revision&&!confirmed[id]){
            retireManualDraft(id,local[id]);
        }
        card.dataset.manualRevision=revision;
        if(manual.has(id))card.querySelector('.pilot-proposal')?.remove();
        const banner=incoming.control_banners?.[id];
        if(active.has(id)&&card.dataset.step!=='photos'&&card.dataset.step!=='waiting'){
            let proposal=card.querySelector('.pilot-proposal');
            if(!banner && incoming.control_banners)proposal?.remove();
            if(banner && !proposal){
                proposal=document.createElement('div');
                proposal.className='pilot-proposal';
                card.querySelector('.cards').before(proposal);
            }
            if(banner && proposal.innerHTML!==banner)proposal.innerHTML=banner;
            const reason=card.querySelector('.reason');
            if(reason && !card.dataset.step)reason.textContent='Контрольная выборка.';
            card.querySelectorAll('.photo-advice').forEach(hint=>hint.remove());
        }
        if(manual.has(id)&&card.querySelector('.reason')&&!card.querySelector('.manual-reason')){
            const message=document.createElement('p');
            message.className='manual-reason';
            message.textContent=revision.startsWith('ordinary-')?'Ручная сверка':'Ручная сверка · для автоматического решения недостаточно данных.';
            card.querySelector('.reason').before(message);
        }
        if(active.has(id)){
            card.querySelector('.manual-reason')?.remove();
            searchText.set(card,card.textContent.toLowerCase());
        }
    }
    if(incoming.cases.length)lastStateRefresh=-Infinity;
}

function refreshAfterPhotos(id, result) {
    // An older poll may still be in flight. Only a subsequent snapshot can re-enable these cards.
    photoGeneration++;
    const affected = result?.affected_ids;
    if (Array.isArray(affected)) {
        for (const cid of affected) if (caseById(cid) && !isFamily(cid)) refreshingPhotos.add(cid);
    } else {
        // A legacy acknowledgement or a conflict gives no information about neighbouring albums.
        for (const card of cases) if (!isFamily(card.dataset.id)) refreshingPhotos.add(card.dataset.id);
    }
    refreshingPhotos.add(id);
    submittedPhotos.add(id);
    photoStatus = result ? 'Привязка сохранена. Обновляем сверку…' : 'Публикация изменилась. Обновляем сверку…';
    render();
    lastQueueRefresh = -Infinity;
    if (queueRefreshing) refreshAgain = true;
    else refreshQueue();
}

function initializePhotos(card) {
    const form = card.querySelector('.photo-form');
    const choices = [...form.querySelectorAll('.photo-choice')];
    const submit = form.querySelector('.photo-submit');
    const status = form.querySelector('.photo-status');
    const all = document.createElement('button');
    all.type = 'button';
    all.className = 'photo-all';
    all.textContent = 'На всех';
    all.title = 'Отметить персонажа на всех фото этого вопроса';
    submit.before(all);
    if (!card.dataset.questionRevision) {
        form.querySelectorAll('input,select,button').forEach(input => input.disabled=true);
        status.textContent = 'Проверяем актуальность альбома…';
        return;
    }
    const values = () => Object.fromEntries(choices.map(row => [row.dataset.frame, row.querySelector('select').value]));
    const update = () => {
        const count = Object.values(values()).filter(Boolean).length;
        status.textContent = `Отмечено ${count} из ${choices.length}`;
        submit.disabled = count !== choices.length;
    };
    all.onclick = () => {
        for (const row of choices) {
            row.querySelector('.photo-check').checked = true;
            row.querySelector('select').value = 'character';
        }
        update();
    };
    const gallery = {
        index: 0,
        canStep(direction) {
            return this.index + direction >= 0 && this.index + direction < choices.length;
        },
        step(direction) {
            if (this.canStep(direction)) this.show(this.index + direction);
        },
        show(index) {
            this.index = index;
            const image = choices[index].querySelector('img');
            dialogImage.src = image.src;
            dialogImage.alt = image.alt;
            updateNav(dialogNav, index, choices.length);
        }
    };
    choices.forEach((row, index) => {
        const check = row.querySelector('.photo-check');
        const select = row.querySelector('select');
        check.onchange = () => {
            select.value = check.checked ? 'character' : '';
            update();
        };
        select.onchange = () => {
            check.checked = select.value === 'character';
            update();
        };
        row.querySelector('.photo-enlarge').onclick = () => {
            dialogGallery = gallery;
            gallery.show(index);
            dialog.showModal();
        };
    });
    form.onsubmit = async event => {
        event.preventDefault();
        if (submit.disabled || savingPhotos || !availableCard(card)) return;
        const payload = {case_id:card.dataset.id, revision:card.dataset.questionRevision, labels:values()};
        const inputs = form.querySelectorAll('input,select,button');
        inputs.forEach(input => input.disabled=true);
        status.textContent = 'Сохраняем привязку…';
        savingPhotos = true;
        let result;
        try {
            result = await request('/api/photos', payload);
            if (result?.saved !== true || result.case_id !== payload.case_id) throw new Error('Нет подтверждения привязки');
        } catch (error) {
            if (error.status !== 409) {
                inputs.forEach(input => input.disabled=false);
                status.textContent = 'Не удалось подтвердить сохранение. Повторите отправку.';
                return;
            }
        } finally {
            savingPhotos = false;
        }
        refreshAfterPhotos(payload.case_id, result);
        if(result?.saved && modelDetails.open)refreshPhotoQuality();
    };
    update();
}

function initializeCase(card) {
    const id = card.dataset.id;
    const select = card.querySelector('.decision');
    const comment = card.querySelector('.comment');
    const status = document.createElement('p');
    const badge=document.createElement('span');
    badge.className='review-priority';
    card.querySelector('.caseid').before(badge);
    if (card.dataset.step === 'waiting') return;
    if (card.dataset.step === 'photos') {
        initializePhotos(card);
        return;
    }
    status.className = 'review-status';
    status.setAttribute('aria-live', 'polite');
    card.querySelector('header').after(status);
    const actions = document.createElement('div');
    actions.className = 'case-actions';
    const note = card.querySelector('.note');
    const noteLabel=document.createElement('span');noteLabel.textContent='Комментарий';
    for(const child of [...note.childNodes])if(child.nodeType===Node.TEXT_NODE)child.remove();
    note.prepend(noteLabel);comment.placeholder='Комментарий к решению (необязательно)';
    const decisions = document.createElement('div');
    decisions.className = 'decision-actions';
    for (const option of [...select.options].filter(option => option.value)) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'decision-action';
        button.dataset.choice = option.value;
        if(option.value==='choice')button.title='Сохранить оба предложения, их цены и условия как отдельные варианты';
        button.textContent = option.textContent;
        button.setAttribute('aria-pressed', 'false');
        button.onclick = event => {
            if (event.detail > 1 || performance.now() < decisionLockUntil) return;
            lockDecisionButtons();
            select.value = option.value;
            select.dispatchEvent(new Event('change'));
        };
        decisions.append(button);
    }
    select.hidden = true;
    actions.append(note, decisions);
    card.append(actions);
    if (local[id]) {
        select.value = local[id].decision || '';
        comment.value = local[id].note || '';
    }
    comment.oninput = () => {
        local[id] = {decision: '', note: comment.value};
        store(id);
    };
    select.onchange = () => {
        local[id] = {decision: select.value, note: comment.value};
        if(card.dataset.manualRevision)local[id].manual_revision=card.dataset.manualRevision;
        if(card.dataset.questionRevision)local[id].question_revision=card.dataset.questionRevision;
        store(id);
        render();
        if (select.value) sync();
    };
}
filter.onchange = search.oninput = undecided.onchange = render;
undecided.checked = !explicitTarget;
queuePrevious.onclick = () => moveCase(-1);
queueNext.onclick = () => moveCase(1);

const dialog = document.querySelector('#photo-dialog');
const dialogImage = dialog.querySelector('img');
const galleryByArticle = new Map();
let focusedGallery = null;
let dialogGallery = null;

function navigation(label) {
    const nav = document.createElement('div');
    nav.className = 'photo-nav';
    const previous = document.createElement('button');
    const next = document.createElement('button');
    previous.type = next.type = 'button';
    previous.textContent = '←';
    next.textContent = '→';
    previous.setAttribute('aria-label', `Предыдущее фото ${label}`);
    next.setAttribute('aria-label', `Следующее фото ${label}`);
    const counter = document.createElement('span');
    counter.className = 'photo-counter';
    counter.setAttribute('aria-live', 'polite');
    nav.append(previous, counter, next);
    return {nav, previous, next, counter};
}

function enableGestures(element, getGallery) {
    let lastWheel = -Infinity;
    let start = null;
    let lastSwipe = -Infinity;
    element.addEventListener('wheel', event => {
        if (event.ctrlKey || event.metaKey) return;
        const gallery = getGallery();
        const delta = Math.abs(event.deltaX) > Math.abs(event.deltaY) ? event.deltaX : event.deltaY;
        if (!gallery || !delta || !gallery.canStep(Math.sign(delta))) return;
        event.preventDefault();
        const time = performance.now();
        if (time - lastWheel < 140) return;
        lastWheel = time;
        gallery.step(Math.sign(delta));
    }, {passive: false});
    element.addEventListener('pointerdown', event => {
        if (event.pointerType === 'touch') start = {x: event.clientX, y: event.clientY};
    });
    element.addEventListener('pointercancel', () => { start = null; });
    element.addEventListener('pointerup', event => {
        if (!start) return;
        const dx = event.clientX - start.x, dy = event.clientY - start.y;
        start = null;
        if (Math.abs(dx) < 44 || Math.abs(dx) < Math.abs(dy) * 1.25) return;
        lastSwipe = performance.now();
        getGallery()?.step(dx < 0 ? 1 : -1);
    });
    return () => performance.now() - lastSwipe < 450;
}

const dialogNav = navigation('в просмотре');
dialogImage.after(dialogNav.nav);
dialogNav.previous.onclick = () => dialogGallery?.step(-1);
dialogNav.next.onclick = () => dialogGallery?.step(1);
enableGestures(dialogImage, () => dialogGallery);

function updateNav(nav, index, length) {
    nav.previous.disabled = index === 0;
    nav.next.disabled = index === length - 1;
    nav.counter.textContent = `${index + 1} / ${length}`;
}

function placeSharedAlbum(card) {
    const grid=card.querySelector('.cards');
    const preview=grid?.querySelector('.preview:has(a[data-scope="Общая галерея публикации"])');
    const placeholder=grid?.querySelector('article:nth-of-type(2) .preview');
    if(!preview||!placeholder||placeholder.querySelector('a')||grid.querySelectorAll('article').length!==2)return;
    const controls=preview.parentElement.querySelector('.gallery-controls');
    if(!controls)return;
    const album=document.createElement('section');
    album.className='shared-album';
    album.setAttribute('aria-label','Общая галерея для A и B');
    const heading=document.createElement('strong');
    heading.textContent='Один пост · общие фото A и B';
    const caption=preview.parentElement.querySelector('.photo-origin');
    caption?.remove();
    placeholder.remove();
    preview.setAttribute('aria-label',album.getAttribute('aria-label'));
    if(!card.querySelector('.shared-source'))album.append(heading);
    album.append(preview,controls);
    grid.prepend(album);
    grid.classList.add('shared-comparison');
    const note=card.querySelector('.shared-question')||[...card.querySelectorAll('.warn')].find(e=>e.textContent.startsWith('Общая галерея для A и B.'));
    if(note&&!note.classList.contains('shared-question'))note.textContent='Собрать A и B на одной странице с выбором варианта или оставить отдельными фигурками?';
    const reason=card.querySelector('.manual-reason');
    if(reason)reason.hidden=true;
    const generic=card.querySelector('.reason');
    if(generic?.textContent.startsWith('Фотографии или параметры модели обновились.'))generic.hidden=true;
    const variants=card.querySelector('[data-choice="variants"]');
    if(variants)variants.textContent='Одна страница, разные варианты';
}

function initializeGallery(article) {
    const heading = document.createElement('div');
    heading.className = 'card-heading';
    heading.append(article.querySelector('.card-letter'), article.querySelector('h3'));
    const title = heading.querySelector('h3');
    title.title=title.textContent;
    let remaining = 3;
    const metadata = document.createElement('div');
    metadata.className = 'card-metadata';
    for (const element of [...article.children]) {
        if (remaining && element.tagName === 'P' && !element.classList.contains('photo-count')) {
            metadata.append(element);
            remaining--;
        }
    }
    heading.append(metadata);
    article.prepend(heading);
    title.tabIndex = -1;
    const offers=article.querySelector(':scope > ul');
    const links=[...article.querySelectorAll(':scope > a:not(.zoom)')];
    if((offers&&offers.children.length)||links.length){
        const details=document.createElement('details');details.className='offer-details';
        const summary=document.createElement('summary');const first=offers?.firstElementChild?.textContent?.trim()||'';
        summary.textContent=(offers?.children.length?`Предложения (${offers.children.length})`:'Источники')+(first?' · '+first.slice(0,100):'');
        details.append(summary);if(offers)details.append(offers);details.append(...links);article.append(details);
    }
    const preview = article.querySelector('.preview');
    const link = preview.querySelector('.zoom');
    if (!link) return;
    const image = link.querySelector('img');
    const thumbs = [...article.querySelectorAll('.thumb')];
    const frames = thumbs.length ? thumbs.map(button => button.dataset.img) : [link.getAttribute('href')];
    const scopes = thumbs.length ? thumbs.map(button => button.dataset.scope || '') : [link.dataset.scope || ''];
    const label = article.querySelector('.card-letter').textContent.trim();
    const nav = navigation(label);
    const controls=document.createElement('div');controls.className='gallery-controls';controls.append(nav.nav);
    const rail=article.querySelector('.thumbs');if(rail)controls.append(rail);preview.after(controls);
    const provenance=document.createElement('p');provenance.className='photo-origin';
    provenance.textContent=scopes[0];provenance.hidden=!scopes[0];controls.after(provenance);
    let index = 0;
    const gallery = {
        article,
        canStep(direction) { return index + direction >= 0 && index + direction < frames.length; },
        step(direction) { if (this.canStep(direction)) this.show(index + direction); },
        show(next) {
            index = next;
            link.href = frames[index];
            image.src = frames[index];
            provenance.textContent=scopes[index];provenance.hidden=!scopes[index];
            updateNav(nav, index, frames.length);
            thumbs.forEach((button, i) => button.setAttribute('aria-pressed', String(i === index)));
            const active = thumbs[index];
            if (active) {
                const rail = active.parentElement;
                const offset = active.getBoundingClientRect().left - rail.getBoundingClientRect().left;
                if (offset < 0) rail.scrollLeft += offset;
                else if (offset + active.offsetWidth > rail.clientWidth) rail.scrollLeft += offset + active.offsetWidth - rail.clientWidth;
            }
            if (dialog.open && dialogGallery === this) {
                dialogImage.src = link.href;
                updateNav(dialogNav, index, frames.length);
            }
        },
    };
    galleryByArticle.set(article, gallery);
    preview.setAttribute('aria-label', `Галерея: ${label}`);
    preview.addEventListener('pointerenter', () => { focusedGallery = gallery; });
    article.addEventListener('focusin', () => { focusedGallery = gallery; });
    const swiped = enableGestures(preview, () => gallery);
    nav.previous.onclick = () => gallery.step(-1);
    nav.next.onclick = () => gallery.step(1);
    thumbs.forEach((button, i) => button.onclick = () => gallery.show(i));
    link.onclick = event => {
        event.preventDefault();
        if (swiped()) return;
        focusedGallery = dialogGallery = gallery;
        dialogImage.src = link.href;
        updateNav(dialogNav, index, frames.length);
        dialog.showModal();
    };
    updateNav(nav, 0, frames.length);
}

const learningStatus = document.createElement('span');
learningStatus.id = 'learning-status';
learningStatus.className = 'hint';
const benchmarkStatus=document.createElement('span');
benchmarkStatus.className='hint';
benchmarkStatus.id='nsfw-benchmark-status';
const modelDetails=document.createElement('details');modelDetails.className='model-details';
const modelSummary=document.createElement('summary');modelSummary.textContent='Статистика моделей';modelDetails.append(modelSummary,learningStatus,benchmarkStatus);connection.after(modelDetails);
const solStatus=document.createElement('span');
solStatus.className='hint';
solStatus.id='photo-quality';
let qualityVersion=0;
async function refreshPhotoQuality(){
    if(apiNamespace||!versionedQuestions)return;
    const version=++qualityVersion;
    try{
        const q=await request('/api/photo-quality');
        if(version!==qualityVersion)return;
        const n=q.matched+q.different;
        const agreement=n?`Совпало с вашими ответами ${q.matched} из ${n} (${Math.round(q.matched*1000/n)/10}%) · расхождений ${q.different}`:'Пока нет сопоставимых ответов';
        solStatus.textContent=`Sol Medium · ${agreement}. Вне расчёта · без подсказки ${q.missing} · Sol не уверен ${q.abstained} · вы не уверены ${q.owner_unsure} · элементы комплектации ${q.accessory}.`+
            (q.unverified_albums?` Старые альбомы без подтверждённой связи с прогнозом · ${q.unverified_albums}.`:'');
    }catch{if(version===qualityVersion)solStatus.textContent='Статистика Sol временно недоступна.';}
}
modelDetails.append(solStatus);
modelDetails.addEventListener('toggle',()=>{if(modelDetails.open)refreshPhotoQuality();});

function appendQueue(queue, family=false) {
    for (const entry of queue.cases || []) {
        if (order.has(entry.id)) continue;
        const template = document.createElement('template');
        template.innerHTML = entry.html;
        const card = template.content.firstElementChild;
        if (!card || card.dataset.id !== entry.id || !card.classList.contains('case') || card.dataset.step==='waiting') continue;
        if (family) card.dataset.reviewSource='family';
        else protectSignedCard(card, queue.controls || []);
        dialog.before(card);
        order.set(entry.id,cases.length);
        searchText.set(card,card.textContent.toLowerCase());
        cases.push(card);
    }
    for(const [id,priority] of Object.entries(queue.priorities || {})){
        const card=caseById(id);
        if(card && (!familyService || isFamily(id)===family))card.dataset.priority=String(priority);
    }
    if (queue.archived) {
        deferred=new Set(queue.deferred || []);
        archived=new Set(queue.archived.filter(id=>order.has(id)));
        if (archived.has(activeId) && queue.replacements?.[activeId] && order.has(queue.replacements[activeId])) activeId=queue.replacements[activeId];
        if (archived.has(activeId) && activeId.startsWith('N-')) {
            const cycle=activeId.split('-').slice(0,3).join('-')+'-';
            const current=cases.findLast(card=>card.dataset.id.startsWith(cycle) && !archived.has(card.dataset.id));
            if (current) activeId=current.dataset.id;
        }
        for (const id of archived) if (local[id]?.decision && !confirmed[id]) saveConflict(id,local[id]);
    }
    if(sampleOption)sampleOption.textContent=`Контрольная выборка (${cases.filter(card=>sampleIds.has(card.dataset.id)&&availableCard(card)).length})`;
    const labels={all:'Все',nsfw:'Сверка категории NSFW',examples:'Твои примеры',variants:'Комплектации',strong:'Вероятный дубль',review:'Нужна сверка'};
    for (const [kind,label] of Object.entries(labels)) {
        const count=cases.filter(card=>availableCard(card) && (kind==='all' || card.dataset.kind===kind)).length;
        let option=[...filter.options].find(option=>option.value===kind);
        if (!count && !option) continue;
        if (!option) { option=document.createElement('option');option.value=kind;filter.append(option); }
        option.textContent=`${label} (${count})`;
    }
    if (queue.learning) {
        const l=queue.learning;
        learningStatus.textContent=`Обучение: ${l.pairs} подтверждённых пар · ${l.groups} независимых групп · проверено новых прогнозов: ${l.verified_correct+l.verified_wrong} · автообъединений по обучению: ${l.automatic_count || 0}`;
    }
    if (queue.nsfw_benchmark?.length) {
        const maximum=Math.max(...queue.nsfw_benchmark.map(m=>m.total));modelSummary.textContent=`Статистика моделей · NSFW · ${maximum} проверенных ответов`;
        benchmarkStatus.textContent='NSFW · '+queue.nsfw_benchmark.map(m=>{
            const [label,version]=m.model.split('@');
            const name=label.replace('-image',' фото').replace('-fusion',' фото+текст').replace('+seller-18plus',' + 18+')+' ('+version.slice(0,6)+')';
            return `${name}: ${m.correct}/${m.total} совпадений, ${m.pending} прогнозов в очереди`;
        }).join(' · ');
    }
}

document.addEventListener('keydown', event => {
    if (event.ctrlKey || event.altKey || event.metaKey || ['INPUT', 'TEXTAREA', 'SELECT'].includes(event.target.tagName) || event.target.isContentEditable) return;
    if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    const current = cases.find(card => card.dataset.id === activeId);
    const gallery = dialog.open ? dialogGallery :
        (focusedGallery?.article.closest('.case') === current ? focusedGallery : galleryByArticle.get(current?.querySelector('article')));
    if (!gallery) return;
    event.preventDefault();
    gallery.step(event.key === 'ArrowLeft' ? -1 : 1);
});
document.querySelector('#photo-close').onclick = () => dialog.close();
dialog.onclick = event => { if (event.target === dialog) dialog.close(); };
dialog.addEventListener('close', () => {
    dialogGallery = null;
    dialogImage.removeAttribute('src');
    dialogImage.alt = 'Увеличенное фото фигурки';
});
render();
sync();
// Read the two journals and the live question index concurrently on first open.
if(liveControls)refreshQueue();
if(versionedQuestions)window.addEventListener('focus',()=>{
    lastStateRefresh=-Infinity;
    sync();
});
setInterval(sync, 5000);
