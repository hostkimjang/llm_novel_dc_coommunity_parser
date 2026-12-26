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

// 해당 클래스의 요소를 짝이 맞는 닫는 태그까지 찾는다. 속성 순서와 관계없고, open="false"도 브라우저처럼 열린 것으로 본다.
function byClass(markup, className) {
  const found = [];
  for (const match of markup.matchAll(/<([a-z][\w-]*)((?:\s[^<>]*)?)>/g)) {
    const classes = match[2].match(/\sclass="([^"]*)"/)?.[1].split(/\s+/) || [];
    if (!classes.includes(className)) continue;
    const from = match.index + match[0].length;
    const tags = new RegExp('<(/?)' + match[1] + '(?:\\s[^<>]*)?>', 'g');
    tags.lastIndex = from;
    let depth = 1, to = from, end = from;
    for (let tag; depth && (tag = tags.exec(markup));) { depth += tag[1] ? -1 : 1; to = tag.index; end = tags.lastIndex; }
    assert.equal(depth, 0, className + ' 닫는 태그 누락');
    found.push({start: match.index, end, tag: match[0], inner: markup.slice(from, to), classes,
      open: /\sopen(?=[\s=]|$)/.test(match[2].replace(/"[^"]*"/g, '""'))});
  }
  return found;
}
function attribute(tag, name) {
  const value = tag.match(new RegExp('\\s' + name + '="([^"]*)"'))?.[1];
  return value?.replace(/&(amp|lt|gt|quot|#39);/g, (_, key) => ({amp:'&',lt:'<',gt:'>',quot:'"','#39':"'"})[key]);
}
// 실제 showModal을 두 모드로 연다. row의 identity·analysis는 모드별 저장 위치에 맞춰 넣는다.
function detailView(presentation = require('../src/llm_batch/monitor/static/presentation.js')) {
  const s = harness();
  s.document.body = {style:{}};
  Object.assign(s, {DashboardPresentation:presentation, historyFileName:'run', _updateModalNavButtons(){}, fmtNum:String,
    TOPICALITY_LABELS:{}, SUBTYPE_LABELS:{}, WORK_RESOLUTION_LABELS:{}, ANCHOR_TYPE_LABELS:{}, ANCHOR_STRENGTH_LABELS:{}});
  vm.runInContext(html.slice(html.indexOf('const _ESC_RE ='), html.indexOf('function escHtml(')), s);
  vm.runInContext(['escHtml','showModal','topicalityMeta','pickDisplayWorkTitle','enumLabel','confBadge','dkv',
    'mergeLiveDetail','hasDetailPayload'].map(actual).join('\n'), s);
  const modal = s.document.getElementById('modal-body');
  modal.style = {};
  s.document.getElementById('detail-modal').style = {};
  s.open = (mode, {identity = {}, analysis = {}, ...row}, summary = {}) => {
    modal.scrollTop = 500;
    s.showModal(mode === 'live' ? s.mergeLiveDetail({post_id:row.post_id, ...summary}, {...row, ...identity, analysis})
      : {...row, analysis_result:{identity, analysis}}, mode);
    assert.equal(modal.scrollTop, 0, mode);
    return modal.innerHTML;
  };
  return s;
}
// 배너의 URL 카드에서 이름, 링크, 복사 버튼, 안내 문구를 읽는다.
function urlCards(body) {
  const banners = byClass(body, 'work-banner');
  assert.equal(banners.length, 1);
  return Object.fromEntries(byClass(banners[0].inner, 'url-card').map(card => {
    const links = byClass(card.inner, 'url-link'), buttons = byClass(card.inner, 'copy-url-btn');
    assert.equal(links.length, buttons.length);
    assert.ok(links.length <= 1);
    return [byClass(card.inner, 'url-card-label')[0].inner, {link: links[0]?.tag, button: buttons[0]?.tag, text: links[0]?.inner,
      href: links[0] && attribute(links[0].tag, 'href'), copy: buttons[0] && attribute(buttons[0].tag, 'data-url'),
      note: links.length ? null : card.inner.match(/<span[^>]*>([^<]*)<\/span>/)[1]}];
  }));
}
const RESOLVED = {identity_state:'resolved_title', work_resolution:'resolved',
  novel_identity:{official_title:'괴담 동아리', heretic_url:'https://example.com/novel'}};
const ZERO_COMMENTS = '이 실행 입력에는 댓글이 포함되지 않았습니다 (0건)';

test('실시간·이력 모달은 배너 → 작품 식별 → 증강·OCR → 원글·댓글 → 접힌 기술 진단 순서로 나온다', () => {
  const s = detailView();
  const identity = {...RESOLVED, reason:'약어 일치', candidate_ledger:{count:1},
    image_evidence_catalog:[{ocr_text:'캡처 대사'}]};
  const row = {post_id:8323735, gallery_id:'webnovel', title:'질문', content:['본문 첫 줄'], comments:['댓글 하나'], token_usage:{},
    run_meta:{decision_call_measurement:{mode:'측정 모드 테스트'}},
    identity, analysis:{notes:'메모 원문', community_augmentation:{topic_summary:'방탈출 속 인물'}}};
  assert.equal(s.hasDetailPayload({image_evidence_catalog:identity.image_evidence_catalog}), true);
  for (const mode of ['live','history']) {
    const body = s.open(mode, row);
    const cards = byClass(body, 'analysis-card');
    assert.equal(cards.length, 2, mode);
    assert.deepEqual(cards.map(card => card.classes.includes('analysis-card-aug')), [false, true], mode);
    const [banner, source, tech] = ['work-banner','source-record','tech-diagnostics'].map(name => {
      const found = byClass(body, name);
      assert.equal(found.length, 1, mode + ' ' + name);
      return found[0];
    });
    assert.deepEqual([source.open, tech.open], [true, false], mode);
    // 구역은 서로 겹치지 않고 이 순서로 이어진다. 각 문구는 제 구역 안에서 차례대로 나온다.
    let sectionEnd = 0;
    for (const [section, texts] of [
      [banner, ['소설명','괴담 동아리','작품 URL','https://example.com/novel','원글 URL','id=webnovel&amp;no=8323735']],
      [cards[0], ['<h3>LLM 작품 식별 판정 · 근거</h3>','약어 일치']],
      [cards[1], ['<h3>Pickvel 벡터 증강 분석 · 캡처 OCR</h3>','방탈출 속 인물','이미지·OCR 근거 · 1건','캡처 대사']],
      [source, ['원본 게시글과 댓글','본문 첫 줄','댓글 1개','댓글 하나']],
      [tech, ['행 token_usage 기록','후보 검토 기록 · JSON','판정 사유 원문','분석 메모','측정 모드 테스트','행 호출·측정 원본 · JSON']],
    ]) {
      assert.ok(section.start >= sectionEnd, mode + ' ' + texts[0]);
      sectionEnd = section.end;
      let previous = -1;
      for (const text of texts) {
        const position = section.inner.indexOf(text, previous + 1);
        assert.ok(position > previous, mode + ' ' + text);
        previous = position;
      }
    }
    assert.equal(body.match(/캡처 대사/g).length, 1);
    for (const record of byClass(body, 'raw-record')) {
      assert.equal(record.open, false, mode);
      assert.ok(record.start > tech.start && record.end < tech.end, mode);
    }
  }
});

test('배너의 작품 URL과 원글 URL은 링크와 복사값이 같고 서로 섞이지 않는다', () => {
  const s = detailView();
  const stored = 'https://gall.dcinside.com/board/view/?id=other&no=9&page=2#comment_1';
  const base = {post_id:12, title:'제목', identity:RESOLVED};
  for (const mode of ['live','history']) {
    for (const [row, source] of [
      [{...base, url:stored, gallery_id:'webnovel'}, stored],
      [{...base, url:'  ', gallery_id:'webnovel'}, 'https://gall.dcinside.com/mgallery/board/view/?id=webnovel&no=12'],
      [{...base, post_id:'0012', gallery_id:'aa &한글'}, 'https://gall.dcinside.com/mgallery/board/view/?id=aa%20%26%ED%95%9C%EA%B8%80&no=0012'],
      // 따옴표와 태그가 섞인 주소도 값은 그대로 두되 속성 밖으로 새지 않는다.
      [{...base, url:'https://example.com/?q="onmouseover=bad()\'<b>&x=1'}, 'https://example.com/?q="onmouseover=bad()\'<b>&x=1'],
    ]) {
      const cards = urlCards(s.open(mode, row));
      assert.deepEqual(Object.keys(cards), ['작품 URL','원글 URL'], mode);
      for (const [label, url] of [['작품 URL','https://example.com/novel'],['원글 URL',source]]) {
        const card = cards[label];
        assert.equal(card.href, url, mode);
        assert.equal(card.copy, url, mode);
        assert.equal(card.text, s.escHtml(url), mode);
        assert.equal(attribute(card.link, 'target'), '_blank');
        assert.equal(attribute(card.link, 'rel'), 'noopener noreferrer');
        // 주소는 클릭 코드에 넣지 않고 data-url로만 전달한다.
        assert.equal(attribute(card.button, 'onclick'), 'copyTextToClipboard(this, this.dataset.url)');
        assert.equal(attribute(card.button, 'aria-label'), label + ' 복사');
        assert.doesNotMatch(card.link + card.button, /\sonmouseover=|<b>/);
      }
    }
    // 저장된 작품 URL이 있어도 작품이 확정되지 않았으면 링크로 내보내지 않는다.
    for (const [state, note] of [[{identity_state:'unresolved_title', work_resolution:'unresolved'}, '작품 미확정'],
      [{identity_state:'unresolved_title', work_resolution:'multi_work'}, '복수 작품'],
      [{identity_state:'non_relevant', work_resolution:'none'}, '대상 작품 없음']]) {
      const cards = urlCards(s.open(mode, {...base, url:stored, identity:{...RESOLVED, ...state}}));
      assert.deepEqual([cards['작품 URL'].href, cards['작품 URL'].note], [undefined, note], mode);
      assert.equal(cards['원글 URL'].href, stored, mode);
    }
  }
});

test('실행 가능한 주소와 잘못된 글 번호로는 링크도 복사 버튼도 만들지 않는다', () => {
  const ui = require('../src/llm_batch/monitor/static/presentation.js');
  const unsafe = ['javascript:alert(1)','JaVaScRiPt:alert(1)',' javascript:alert(1)','java\nscript:alert(1)',
    'data:text/html,<script>bad()</script>','vbscript:bad()','//evil.example/a','https://','https:// evil.example', 7, {}, null];
  const invalidIds = ['obj', true, -1, 0, '-1', '0', '000', '', '12a', '1e3', '１２', 1.5, NaN, 2 ** 53, [12], {no:12}, null];
  // 주소 함수가 없거나 글 번호를 검사하지 않는 구버전 presentation.js가 캐시에 남아 있어도 결과가 같아야 한다.
  const legacy = {...ui, resolveSourcePostUrl: row => 'https://gall.dcinside.com/mgallery/board/view/?id=' + row.gallery_id + '&no=' + row.post_id};
  for (const presentation of [ui, legacy, {...ui, resolveSourcePostUrl: undefined}]) {
    const s = detailView(presentation);
    for (const mode of ['live','history']) {
      for (const url of unsafe) {
        const identity = {...RESOLVED, novel_identity:{official_title:'괴담 동아리', heretic_url:url}};
        const body = s.open(mode, {post_id:12, title:'<img src=x onerror=bad()>', url, identity}), cards = urlCards(body);
        assert.deepEqual([cards['작품 URL'].link, cards['작품 URL'].note], [undefined, '작품 URL 미기록'], mode + ' ' + url);
        assert.deepEqual([cards['원글 URL'].link, cards['원글 URL'].note], [undefined, '원글 주소 정보 없음'], mode + ' ' + url);
        assert.doesNotMatch(body, /(?:href|data-url)="\s*(?:javascript|data|vbscript|\/\/)|<img|<script/i, mode + ' ' + url);
        assert.doesNotMatch(s.document.getElementById('modal-subtitle').innerHTML, /<a\b/);
        // 갤러리와 글 번호를 알면 위험한 주소 대신 새로 만든 원글 주소를 쓴다.
        assert.equal(urlCards(s.open(mode, {post_id:12, title:'제목', url, gallery_id:'webnovel', identity}))['원글 URL'].href,
          'https://gall.dcinside.com/mgallery/board/view/?id=webnovel&no=12', mode + ' ' + url);
      }
      for (const post_id of invalidIds) {
        const body = s.open(mode, {post_id, title:'제목', gallery_id:'webnovel', identity:RESOLVED});
        assert.equal(urlCards(body)['원글 URL'].link, undefined, mode + ' ' + JSON.stringify(post_id));
        assert.doesNotMatch(body, /gall\.dcinside\.com/, mode + ' ' + JSON.stringify(post_id));
        assert.doesNotMatch(s.document.getElementById('modal-subtitle').innerHTML, /<a\b/);
      }
    }
  }
});

test('URL 복사 버튼은 data-url을 그대로 복사하고 성공·실패를 알린 뒤 원래 문구로 돌아온다', async () => {
  const source = 'https://example.com/?a=1&b="따옴표"';
  const failing = () => { throw new Error('denied'); };
  for (const [name, writeText, execCommand, copied, usesFallback] of [
    ['클립보드 성공', async () => {}, failing, true, false],
    ['클립보드 거절 뒤 대체 성공', async () => failing(), () => true, true, true],
    ['클립보드 없음', null, () => true, true, true],
    ['대체 복사 실패', null, () => false, false, true],
    ['대체 복사 예외', async () => failing(), failing, false, true],
  ]) {
    const s = detailView(), written = [], inputs = [], timers = new Map();
    let nextTimer = 0, focused = 0;
    Object.assign(s, {
      navigator: writeText ? {clipboard:{writeText(text) { written.push(text); return writeText(); }}} : {},
      setTimeout(run, delay) { timers.set(++nextTimer, {run, delay}); return nextTimer; }, clearTimeout(id) { timers.delete(id); },
    });
    Object.assign(s.document, {
      activeElement: {focus() { focused++; }},
      createElement: () => ({style:{}, setAttribute(){}, select(){ this.selected = true; }, remove(){ this.removed = true; }}),
      execCommand(command) { assert.equal(command, 'copy'); assert.ok(inputs.at(-1).selected); return execCommand(); },
    });
    s.document.body.appendChild = input => inputs.push(input);
    vm.runInContext(['copyTextToClipboard','copyModalJson'].map(actual).join('\n'), s);
    const cards = urlCards(s.open('live', {post_id:12, title:'제목', url:source, identity:RESOLVED}));
    for (const card of Object.values(cards)) {
      const classes = new Set();
      s.button = {dataset:{url:attribute(card.button, 'data-url')}, textContent:'복사', classList:{
        toggle(value, on) { classes[on ? 'add' : 'delete'](value); }, remove(value) { classes.delete(value); }}};
      // 화면에 넣은 클릭 코드를 그대로 실행한다. 연속으로 눌러도 되돌리는 예약은 하나만 남는다.
      const click = () => vm.runInContext('(function(){return ' + attribute(card.button, 'onclick') + ';}).call(button)', s);
      for (let i = 0; i < 2; i++) assert.equal(await click(), copied, name);
      assert.equal(s.button.textContent, copied ? '복사됨' : '복사 실패', name);
      assert.equal(classes.has('copied'), copied, name);
      if (writeText) assert.equal(written.at(-1), card.href, name);
      if (usesFallback) assert.equal(inputs.at(-1).value, card.href, name);
      assert.equal(timers.size, 1, name);
      const [[id, timer]] = timers;
      timers.delete(id);
      timer.run();
      assert.deepEqual([s.button.textContent, classes.size], ['복사', 0], name);
    }
    assert.equal(inputs.length, usesFallback ? 4 : 0, name);
    assert.ok(inputs.every(input => input.removed), name);
    assert.equal(focused, inputs.length, name);
    // 상세 JSON 복사는 문자열 하나만 넘기며, 화면에만 쓰는 경고 필드는 빼고 복사한다.
    s._modalCurrentData = {post_id:12, title:'제목', _detail_warning:'불완전'};
    const button = {textContent:'JSON'};
    await s.copyModalJson(button);
    assert.equal(button.textContent, copied ? '복사됨' : '복사 실패', name);
    assert.deepEqual(JSON.parse(usesFallback ? inputs.at(-1).value : written.at(-1)), {post_id:12, title:'제목'}, name);
  }
});

test('댓글 0건은 경고하고, 댓글 수를 모르거나 내용만 빠진 경우에는 0건으로 단정하지 않는다', () => {
  const s = detailView();
  const shown = (mode, fields, summary) => {
    const body = s.open(mode, {post_id:12, title:'제목', content:['본문'], identity:RESOLVED, ...fields}, summary);
    const source = byClass(body, 'source-record')[0].inner;
    const pill = byClass(byClass(body, 'work-banner')[0].inner, 'meta-pill').find(item => item.inner.startsWith('댓글'));
    const headings = byClass(source, 'detail-section-title').map(item => item.inner);
    assert.equal(headings.at(-1), pill.inner, mode);
    assert.equal(body.split(ZERO_COMMENTS).length, source.split(ZERO_COMMENTS).length, mode);
    return {label: pill.inner, highlighted: pill.classes.includes('warning'), warnings: source.split(ZERO_COMMENTS).length - 1, source};
  };
  for (const mode of ['live','history']) {
    for (const fields of [{comments:[]}, {comments:[], comment_count:0}, {comment_count:0}, {comments:null, comment_count:0}]) {
      const {label, highlighted, warnings} = shown(mode, fields);
      assert.deepEqual([label, highlighted, warnings], ['댓글 0개', true, 1], mode + ' ' + JSON.stringify(fields));
    }
    // 직전 글의 0건 경고가 다음 글에 남지 않는다.
    for (const fields of [{}, {comments:null}, {comments:undefined, comment_count:undefined}, {comments:null, comment_count:null},
      {comment_count:'0'}, {comment_count:-1}, {comment_count:false}]) {
      const {label, highlighted, warnings, source} = shown(mode, fields);
      assert.deepEqual([label, highlighted, warnings], ['댓글 수 미확인', false, 0], mode + ' ' + JSON.stringify(fields));
      assert.match(source, /저장된 댓글 내용이 없습니다/);
      assert.doesNotMatch(source, /0건|0개/);
    }
    // 전체 건수만 있고 내용이 저장되지 않은 경우도 0건이 아니다.
    for (const fields of [{comment_count:37}, {comments:[], comment_count:37}]) {
      const {label, highlighted, warnings, source} = shown(mode, fields);
      assert.deepEqual([label, highlighted, warnings], ['댓글 37개', false, 0], mode + ' ' + JSON.stringify(fields));
      assert.match(source, /저장된 댓글 내용이 없습니다/);
    }
    const comments = ['문자열 댓글', {comment_id:7, author:'<b>글쓴이</b>', content:'객체 댓글', reply_to_comment_id:3}];
    const {label, warnings, source} = shown(mode, {comments, comment_count:37});
    assert.deepEqual([label, warnings], ['댓글 37개', 0], mode);
    assert.match(source, /문자열 댓글[\s\S]*#7 · &lt;b&gt;글쓴이&lt;\/b&gt; · #3에 대한 답글[\s\S]*객체 댓글/);
    assert.equal(shown(mode, {comments}).label, '댓글 2개', mode);
  }
  // 상세 응답에 댓글 정보가 없으면 요약의 미상 상태를 0건으로 바꾸지 않는다.
  assert.equal(shown('live', {}, {comment_count:null}).warnings, 0);
  assert.equal(shown('live', {}, {comment_count:null}).label, '댓글 수 미확인');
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
