const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const html = fs.readFileSync(process.env.DASHBOARD_HTML || path.join(__dirname, '../src/llm_batch/monitor/static/index.html'), 'utf8');
function actual(name) {
  const marker = html.includes(`async function ${name}(`) ? `async function ${name}(` : `function ${name}(`;
  const start = html.indexOf(marker);
  assert.ok(start >= 0, name);
  const end = html.indexOf('\n}', start);
  assert.ok(end > start, name);
  return html.slice(start, end + 2);
}
function harness(fetchImpl) {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {textContent:'',innerHTML:'',classList:{remove(){},add(){},toggle(){}}});
    return nodes.get(id);
  };
  const s = {document:{getElementById:node}, parallelCount:1, activeWorkers:new Map([[50,{}]]),
    doneSteps:new Set(['old']),recallCounts:{old:1},workerLogs:new Map([[-1,['old']]]),currentLogWorker:-1,
    liveResultPage:[{post_id:50}],liveCurrentPage:0,liveTotalResults:1,livePageLoading:false,
    liveResultGeneration:0,_livePendingReloadPage:null,liveInitialPageLoaded:true,livePendingRestoreItems:[{post_id:50}],
    liveCachedSnapshot:{items:[{post_id:50}],total:1,page:0},_cacheSaveResultsLastTs:Date.now(),
    liveSearchQuery:'',liveRelevanceFilter:'all',LIVE_PAGE_SIZE:100,slangDbLoaded:true,WORKER_TAB_COLORS:['blue'],
    currentTab:'live',rendered:[],cacheWrites:[],statuses:[],
    renderNativeProgress(){},setLlmSuspendState(){},resetPipelineSteps(){},clearFlowLog(){},toggleParallelUI(){},
    resetLogGridState(){},updateLogViewUI(){},
    renderWorkerCards(){},renderLiveResults(){s.rendered.push(s.liveResultPage.map(r=>r.post_id));},
    _cacheSaveResults(){s.cacheWrites.push(s.liveResultPage.map(r=>r.post_id));},
    updateStatus(status){s.statuses.push(status);},Date,Map,Set,URLSearchParams,console,
    fetch:fetchImpl || (()=>Promise.resolve({json:()=>Promise.resolve({batch_status:'FAILED',done_count:0})}))};
  const storage = html.slice(html.indexOf('let storageProgress ='), html.indexOf('let lastKnownStatus ='));
  const render = html.slice(html.indexOf('function renderStorageProgress('), html.indexOf('function handleEvent('));
  vm.createContext(s);
  vm.runInContext(storage + render, s);
  vm.runInContext(['handleEvent','loadLiveResults','_restoreLiveResultsFromCache'].map(actual).join('\n'),s);
  return s;
}
function prepare(s) {s.handleEvent({type:'batch_prepare',data:{run_id:'new-failed',parallel_count:1,total:1}});}

test('실시간·이력 모달에서 작품 배너, LLM 설명, 증강 분석, OCR이 원문과 기술 진단보다 먼저 나온다', () => {
  const s = harness();
  s.document.body = {style:{}};
  Object.assign(s, {DashboardPresentation:require('../src/llm_batch/monitor/static/presentation.js'),
    historyFileName:'run', _updateModalNavButtons(){}, TOPICALITY_LABELS:{}, SUBTYPE_LABELS:{},
    WORK_RESOLUTION_LABELS:{}, ANCHOR_TYPE_LABELS:{}, ANCHOR_STRENGTH_LABELS:{}});
  vm.runInContext(['showModal','topicalityMeta','pickDisplayWorkTitle','enumLabel','confBadge','dkv',
    'mergeLiveDetail','hasDetailPayload'].map(actual).join('\n'),s);
  s.escHtml = value => s.DashboardPresentation.safeLink('', String(value ?? ''));
  const identity = {reason:'약어 일치', work_resolution:'resolved', candidate_ledger:{count:1},
    novel_identity:{official_title:'괴담 동아리',heretic_url:'https://example.com/novel'},
    image_evidence_catalog:[{ocr_text:'캡처 대사'}]};
  const analysis = {community_augmentation:{topic_summary:'방탈출 속 인물'}};
  const row = {post_id:8323735, title:'질문', comments:['댓글'], token_usage:{},
    run_meta:{decision_call_measurement:{mode:'측정 모드 테스트'}}};
  assert.equal(s.hasDetailPayload({image_evidence_catalog:identity.image_evidence_catalog}), true);
  for (const mode of ['live','history']) {
    const modal = s.document.getElementById('modal-body');
    modal.style = {};
    modal.scrollTop = 500;
    s.document.getElementById('detail-modal').style = {};
    s.showModal(mode === 'live' ? s.mergeLiveDetail(row,{...identity,analysis})
      : {...row,analysis_result:{identity,analysis}},mode);
    assert.equal(modal.scrollTop,0);
    const body = modal.innerHTML;
    let previous = -1;
    for (const text of ['괴담 동아리','https://example.com/novel','LLM 판정 이유','약어 일치',
      'Pickvel 증강 분석','방탈출 속 인물','캡처 대사','판정 사유 원문','행 token_usage 기록',
      '후보 검토 기록 · JSON','측정 모드 테스트','행 호출·측정 원본 · JSON','원본 게시글과 댓글']) {
      const position = body.indexOf(text);
      assert.ok(position > previous, mode + ' ' + text);
      previous = position;
    }
    assert.equal(body.match(/캡처 대사/g).length,1);
  }
});

test('Slang DB 상태별 배지와 공통 색상은 두 테마에서 본문 대비를 유지한다', () => {
  const s = harness();
  Object.assign(s,{slangDbUpdatedAt:'',slangDbTotalRows:1,slangDbSummary:{},slangDbCurrentPage:0,
    slangDbPageSize:100,formatDateTimeLabel:String,fmtNum:String,escHtml:String,updateSlangDbPager(){},
    slangDbRows:[{title:'제목',conflict_terms:['21세기무림'],pending_terms:['검토'],slang_terms:['별칭'],family_alias_terms:['계열']}]});
  vm.runInContext(actual('renderSlangDbRows'),s);
  s.renderSlangDbRows();
  const body = s.document.getElementById('slang-db-body').innerHTML;
  for (const [name,text] of Object.entries({conflict:'21세기무림',pending:'검토',slang:'별칭',family:'계열'})) {
    assert.ok(body.includes('term-chip term-' + name + '">' + text));
  }
  const css = fs.readFileSync(path.join(__dirname,'../src/llm_batch/monitor/static/dashboard.css'),'utf8');
  const themes = [...css.matchAll(/:root(?:\[data-theme="dark"\])?\s*\{([^}]+)\}/g)];
  assert.equal(themes.length,2);
  function luminance(hex) {
    const [r,g,b] = hex.match(/../g).map(value => parseInt(value,16)/255)
      .map(x => x <= .04045 ? x/12.92 : ((x+.055)/1.055)**2.4);
    return .2126*r + .7152*g + .0722*b;
  }
  for (const [,theme] of themes) {
    const colors = Object.fromEntries([...theme.matchAll(/--([\w-]+):#([\da-f]{6});/gi)].map(([,key,value])=>[key,value]));
    for (const key of ['danger','warning','info','family','accent','secondary','ink']) {
      const bg = colors[key + '-soft'] || colors['surface-hover'];
      const ratio = (luminance(colors[key])+.05)/(luminance(bg)+.05);
      assert.ok(Math.max(ratio,1/ratio) >= 7, key + ' ' + bg);
    }
  }
});

test('old50 → prepare → failed에서 결과 행·복원 캐시·누계를 지운다',async()=>{
  const s=harness();prepare(s);
  assert.equal(s.liveResultPage.length,0);assert.equal(s.liveTotalResults,0);
  assert.equal(s.livePendingRestoreItems.length,0);assert.equal(s.liveCachedSnapshot.items.length,0);
  assert.equal(s._cacheSaveResultsLastTs,0);assert.equal(s.activeWorkers.size,0);
  assert.equal(s.rendered.at(-1).length,0);assert.equal(s.cacheWrites.at(-1).length,0);
  assert.equal(s._restoreLiveResultsFromCache(),false);
  s.handleEvent({type:'batch_failed',data:{run_id:'new-failed'}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(s.statuses.at(-1).batch_status,'FAILED');assert.equal(s.liveResultPage.length,0);
});
test('이전 실행의 지연 results 응답은 새 실패 표에 다시 삽입하지 않는다',async()=>{
  let resolve;const s=harness(()=>new Promise(r=>{resolve=r;}));
  const pending=s.loadLiveResults(0);prepare(s);
  resolve({json:async()=>({items:[{post_id:50}],total:1})});await pending;
  assert.equal(s.liveResultPage.length,0);assert.equal(s.liveTotalResults,0);
  assert.equal(s.livePageLoading,false);assert.equal(s.liveInitialPageLoaded,false);
});
test('이전 요청의 실패도 과거 캐시를 재복원하지 않는다',async()=>{
  let reject;const s=harness(()=>new Promise((_,r)=>{reject=r;}));
  const pending=s.loadLiveResults(0);prepare(s);reject(new Error('old request'));await pending;
  assert.equal(s.liveResultPage.length,0);assert.equal(s.liveTotalResults,0);
  assert.equal(s._restoreLiveResultsFromCache(),false);
});
test('새 실행 응답과 기존 batch_start 초기화는 유지한다',async()=>{
  const s=harness(()=>Promise.resolve({json:async()=>({items:[{post_id:51}],total:1})}));
  prepare(s);await s.loadLiveResults(0);
  assert.equal(s.liveResultPage[0].post_id,51);assert.equal(s.liveTotalResults,1);
  s.handleEvent({type:'batch_start',data:{parallel_count:1}});
  assert.equal(s.liveResultPage.length,0);assert.equal(s.liveTotalResults,0);
});
test('필터를 바꾸면 맨 위 글이 같아도 표 전체를 다시 그리고, 실시간 새 결과는 앞에만 추가한다',async()=>{
  const all=Array.from({length:100},(_,i)=>({post_id:1000-i,is_relevant:i%8===0}));
  const relevant=all.filter(row=>row.is_relevant);
  const requests=[];
  const s=harness(url=>{requests.push(url);const items=url.includes('relevance=relevant')?relevant:all;
    return Promise.resolve({json:async()=>({items,total:items.length})});});
  // 실제 렌더러가 쓰는 만큼만 tbody를 흉내 낸다. rebuilds는 전체 재구성 횟수다.
  let rows=[],rebuilds=0;
  const parse=markup=>[...markup.matchAll(/<tr data-id="(\d+)"><td>(\d+)<\/td><\/tr>/g)].map(m=>({id:Number(m[1]),number:m[2],
    querySelector:()=>({textContent:m[2]}),remove(){rows=rows.filter(row=>row!==this);}}));
  const tbody={get children(){return rows;},get firstElementChild(){return rows[0]||null;},
    get lastElementChild(){return rows.at(-1)||null;},set innerHTML(markup){rebuilds++;rows=parse(markup);},
    insertAdjacentHTML(where,markup){assert.equal(where,'afterbegin');rows=[...parse(markup),...rows];}};
  const node=s.document.getElementById;
  s.document.getElementById=id=>id==='results-body'?tbody:node(id);
  s.updateLivePager=()=>{};s.liveFilterActive=()=>s.liveRelevanceFilter!=='all'||s.liveSearchQuery!=='';
  s.buildLiveResultRowHtml=(row,number)=>`<tr data-id="${row.post_id}"><td>${number}</td></tr>`;
  vm.runInContext(html.slice(html.indexOf('let _lastRenderedTopPostId ='),html.indexOf('function mergeLiveResults(')),s);
  vm.runInContext(actual('upsertLiveResult'),s);
  s.renderLiveResults=()=>vm.runInContext('renderLiveResultsNow()',s);

  await s.loadLiveResults(0);
  assert.equal(rows.length,100);
  s.liveRelevanceFilter='relevant';await s.loadLiveResults(0);
  assert.equal(relevant[0].post_id,all[0].post_id);
  assert.match(requests.at(-1),/relevance=relevant/);
  assert.deepEqual(rows.map(row=>row.id),relevant.map(row=>row.post_id));
  s.liveRelevanceFilter='all';await s.loadLiveResults(0);
  assert.deepEqual(rows.map(row=>row.id),all.map(row=>row.post_id));
  const before=rebuilds;
  s.renderLiveResults();assert.equal(rebuilds,before);
  s.upsertLiveResult({post_id:2000});
  assert.equal(rebuilds,before);assert.equal(rows.length,100);
  assert.deepEqual(rows.slice(0,2).map(row=>row.id),[2000,1000]);assert.equal(rows[0].number,'101');
});
test('hybrid-m3의 expert_start·expert_done을 워커 단계로 잇고 모르는 이름은 무시한다',()=>{
  const ui=require('../src/llm_batch/monitor/static/presentation.js');
  const s=harness();s.parallelCount=12;s.progressEventTime=()=>1000;
  const worker={worker_id:3,startedAt:500,expert:'',status:'',doneSteps:new Set(),skippedSteps:new Set(),recallCounts:{},flowLog:[]};
  s.activeWorkers=new Map([[77,worker]]);
  const send=(type,expert)=>s.handleEvent({type,data:{worker_id:3,post_id:77,expert,detail:'t1',engine:'hybrid-m3'}});
  const active=()=>[...ui.renderWorkerFlow(worker,null).matchAll(/data-step="(\w+)" data-state="active"/g)].map(m=>m[1]);
  for(const [name,stage] of [['Gatekeeper','gatekeeper'],['Decoder','decoder'],['Verifier','verifier'],['Critic','critic'],
    ['SubjectFocusVerifier','verifier'],['UnifiedEvidenceVerifier','verifier']]){
    send('expert_start',name);
    assert.equal(worker.expert,stage);assert.equal(worker.status,'running');assert.equal(worker.expertStartedAt,1000);
    assert.deepEqual(active(),[stage]);
    send('expert_done',name);
    assert.equal(worker.status,'done');assert.ok(worker.doneSteps.has(stage));assert.deepEqual(active(),[]);
  }
  assert.deepEqual([...worker.doneSteps],['gatekeeper','decoder','verifier','critic']);
  send('expert_start','Critic');
  const before=JSON.stringify([worker.expert,worker.status,[...worker.doneSteps],worker.flowLog]);
  for(const name of ['FutureStage','constructor','__proto__','toString','',null,undefined,7]){
    send('expert_start',name);send('expert_done',name);
  }
  assert.equal(JSON.stringify([worker.expert,worker.status,[...worker.doneSteps],worker.flowLog]),before);
  // 순차 실행도 같은 변환을 거쳐 상단 단계 띠를 갱신한다.
  const calls=[];s.parallelCount=1;s.updatePipeline=(...args)=>calls.push(args.slice(0,2));s.addFlowEntry=()=>{};
  send('expert_start','SubjectFocusVerifier');send('expert_done','SubjectFocusVerifier');send('expert_start','FutureStage');
  assert.deepEqual(calls,[['verifier','running'],['verifier','done']]);
});
test('SSE 오류가 이어져도 재연결은 하나만 예약하고 최대 8초까지만 늦춘다',()=>{
  const sources=[],timers=new Map();let nextTimer=0;
  const node={className:'',textContent:''};
  const s={document:{getElementById:()=>node},sse:null,sseReconnectAttempts:0,lastEventTime:0,sseRestorePending:false,Date,JSON,Math,
    EventSource:class{constructor(url){this.url=url;this.closed=0;sources.push(this);}addEventListener(){}close(){this.closed++;}},
    setTimeout(run,delay){timers.set(++nextTimer,{run,delay});return nextTimer;},clearTimeout(id){timers.delete(id);}};
  vm.createContext(s);
  vm.runInContext(html.slice(html.indexOf('let sseReconnectTimer ='),html.indexOf('// 연결 상태 감시')),s);
  const fire=()=>{const [id,timer]=[...timers][0];timers.delete(id);timer.run();return timer.delay;};
  s.connectSSE();
  const delays=[];
  for(let round=0;round<5;round++){
    const source=sources.at(-1);
    source.onerror();source.onerror();source.onerror();
    assert.equal(timers.size,1);assert.ok(source.closed>=1);
    assert.equal(node.textContent,`● 재연결 중... (${round+1})`);
    delays.push(fire());
    assert.equal(sources.length,round+2);assert.equal(timers.size,0);
    source.onerror();assert.equal(timers.size,0);  // 교체된 연결의 늦은 오류
  }
  assert.deepEqual(delays,[2000,4000,8000,8000,8000]);
  sources.at(-1).onopen();assert.equal(node.textContent,'● 연결됨');
  sources.at(-1).onerror();assert.equal([...timers.values()][0].delay,2000);
  // 60초 감시가 먼저 재연결하면 남은 예약을 취소해 연결이 둘로 늘지 않는다.
  s.connectSSE();assert.equal(timers.size,0);assert.equal(sources.filter(source=>!source.closed).length,1);
});
