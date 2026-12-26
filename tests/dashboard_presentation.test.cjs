const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');
const ui = require('../src/llm_batch/monitor/static/presentation.js');

// 렌더링한 HTML에서 해당 클래스의 요소를 모두 찾는다. 속성 순서와 open 유무에 관계없이 짝이 맞는 닫는 태그까지 읽는다.
// open="false"도 브라우저에서는 열린 상태이므로 속성이 있으면 열린 것으로 센다.
function elementsByClass(html, className) {
  const found = [];
  for (const match of html.matchAll(/<([a-z][\w-]*)((?:\s[^<>]*)?)>/g)) {
    const classes = match[2].match(/\sclass="([^"]*)"/)?.[1].split(/\s+/) || [];
    if (!classes.includes(className)) continue;
    const contentStart = match.index + match[0].length;
    const tags = new RegExp('<(/?)' + match[1] + '(?:\\s[^<>]*)?>', 'g');
    tags.lastIndex = contentStart;
    let depth = 1, contentEnd = contentStart, end = contentStart;
    for (let tag; depth && (tag = tags.exec(html));) {
      depth += tag[1] ? -1 : 1;
      contentEnd = tag.index;
      end = tags.lastIndex;
    }
    assert.equal(depth, 0, className + ' 닫는 태그 누락');
    found.push({ start: match.index, end, inner: html.slice(contentStart, contentEnd),
      open: /\sopen(?=[\s=]|$)/.test(match[2].replace(/"[^"]*"/g, '""')) });
  }
  return found;
}

function countOf(html, text) {
  return html.split(text).length - 1;
}

// 접어 둔 원문·JSON을 빼고 처음부터 화면에 보이는 부분만 남긴다.
function withoutRawRecords(html) {
  let visible = '', at = 0;
  for (const record of elementsByClass(html, 'raw-record')) {
    if (record.start < at) continue;  // 다른 원문 안에 든 원문은 이미 뺐다.
    visible += html.slice(at, record.start);
    at = record.end;
  }
  return visible + html.slice(at);
}

// 속성 없는 같은 모양의 칩·문단에서 글자만 순서대로 읽는다.
function textsByClass(html, className) {
  return elementsByClass(html, className).map(element => element.inner);
}

// 식별 카드와 증강 카드를 제목 문구가 아니라 클래스로 나눈다.
function analysisCards(html) {
  const cards = elementsByClass(html, 'analysis-card'), aug = elementsByClass(html, 'analysis-card-aug');
  assert.equal(cards.length, 2);
  assert.equal(aug.length, 1);
  assert.equal(aug[0].start, cards[1].start);
  return { identity: cards[0].inner, aug: aug[0].inner };
}

// 요약과 구조화 진단 원본 JSON을 나눈다. 경계가 정확히 하나가 아니면 원본을 요약으로 잘못 검사할 수 있으므로 실패한다.
function splitStructuredRecord(html) {
  const records = elementsByClass(html, 'raw-record')
    .filter(record => record.inner.startsWith('<summary>구조화 진단 원본 · JSON</summary>'));
  assert.equal(records.length, 1, '구조화 진단 원본 경계 ' + records.length + '개');
  return { structured: html.slice(0, records[0].start), raw: records[0].inner, open: records[0].open };
}

// 원글 주소를 만들 수 없는 글 번호. 문자열로 바꾸면 숫자처럼 보이는 값도 포함한다.
const invalidPostIds = ['obj', true, false, -1, 0, '-1', '0', '000', '', ' ', '12a', '1e3', '0x10', '１２', 1.5, NaN, Infinity,
  2 ** 53, [12], { no: 12 }, null, undefined];

function nativeViewFixture(guard = 'PUBLISH') {
  const sha = 'a'.repeat(64), scope = 'b'.repeat(64);
  const flags = {public_apply: false, publication_authority: false, central_db_write: false,
    actual_quality_evaluated: false, formal_kpi_status: 'NOT_ESTIMABLE'};
  const provider = {execution_status: 'PROVIDER_EVIDENCE_STORED', guard_status: 'GUARD_NOT_EVALUATED',
    client_http_invocations: 1, actual_external_call_count: 0, data_kind: 'TEST_SYNTHETIC', report_sha256: sha};
  const native = {...flags, status: 'COMPLETED_NATIVE_IO', guard_status: guard, publication_scope_id: scope,
    data_kind: 'TEST_SYNTHETIC', transport_mode: 'TEST_DOUBLE', client_http_invocations: 5,
    actual_external_call_count: 0, remote_dispatch_count: null, remote_dispatch_status: 'UNKNOWN',
    receipt_sha256: sha, native_counts_complete: true, price: null,
    time_scope: 'THROUGH_TERMINAL_DURABLE_READBACK', finalization_write_in_time_scope: false};
  const states = ['COMPLETED_NATIVE_IO', 'PROVIDER_EVIDENCE_STORED', 'NOT_EXECUTED', 'SKIPPED', 'INCOMPLETE'];
  const rows = states.map((state, i) => ({...flags, input_index: i + 1, post_id: i === 1 ? '101' : 101 + i,
    execution_status: state, capture_status: i < 2 ? 'CAPTURED' : 'NOT_ADMITTED', reason_codes: [],
    result_sha256: sha, provider: i < 2 ? {...provider} : null, native: i === 0 ? native : null,
    provider_report_ref: i < 2 ? {path: 'provider.json', sha256: sha, bytes: 128} : null,
    native_receipt_ref: i === 0 ? {path: 'native.json', sha256: sha, bytes: 256} : null}));
  const counts = Object.fromEntries([...states, 'NOT_AVAILABLE', 'ERROR'].map(state => [state, states.includes(state) ? 1 : 0]));
  const aggregate = {...flags, schema_version: 'recovery_native_dashboard_aggregate_v1', aggregate_sha256: sha,
    batch: null, batch_report_ref: null,
    base_run: {run_id: 'native-current', publication_scope_id: sha, policy_sha256: sha, input_count: rows.length},
    rows, counts: {input_count: rows.length, states: counts, client_http_invocations: null,
      actual_external_call_count: null, remote_dispatch_count: null, remote_dispatch_status: 'UNKNOWN'}};
  return {view: {binding_status: 'BOUND', verification_scope: 'FILE_AND_BASE_BINDING_ONLY', reason_codes: [],
    aggregate, row: rows[0]}, context: {post_id: 101, recovery_native_export_manifest: {binding_status: 'BOUND',
      summary: {run_id: 'native-current', publication_scope_id: sha, input_post_count: rows.length}}, run_manifest: {binding_status: 'BOUND',
      summary: {run_id: 'native-current', publication_scope_id: sha}}}};
}

test('native 별도 guard는 원래 provider 미평가와 전체 입력 분모를 함께 표시한다', () => {
  for (const guard of ['PUBLISH', 'HOLD']) {
    const {view, context} = nativeViewFixture(guard), before = JSON.stringify(view);
    const html = ui.renderRunContext({...context, recovery_native_execution: view});
    for (const text of ['R6 native 복구', 'GUARD_NOT_EVALUATED', 'FILE_AND_BASE_BINDING_ONLY',
      'TEST_DOUBLE', 'TEST_SYNTHETIC', 'NOT_EXECUTED', 'SKIPPED', 'INCOMPLETE', 'NOT_ESTIMABLE',
      '원래 공개 결과를 변경하지 않습니다', '합성 HTTP mock 기록']) assert.ok(html.includes(text), text);
    assert.match(html, new RegExp('별도 native guard 판정</div><div class="value">' + guard + '<'));
    assert.match(html, /전체 입력 수<\/div><div class="value">5</);
    assert.match(html, /native 포함 client 호출 수<\/div><div class="value">5</);
    assert.match(html, /native 포함 실제 외부 호출 수<\/div><div class="value">0</);
    assert.match(html, /client HTTP 누적 호출 수<\/div><div class="value">null · 산정값 없음/);
    assert.match(html, /최종 저장 시간 포함<\/div><div class="value">false</);
    assert.match(html, /공개 권한<\/div><div class="value">false</);
    assert.equal(JSON.stringify(view), before);
  }
});

test('native 미실행·provider only·부분 manifest는 정직하게 표시하고 완료로 승격하지 않는다', () => {
  const {view, context} = nativeViewFixture();
  context.run_manifest.binding_status = 'PARTIAL';
  for (const i of [1, 2, 3, 4]) {
    view.row = view.aggregate.rows[i]; context.post_id = view.row.post_id;
    const html = ui.renderRecoveryNative(view, context);
    assert.ok(html.includes(view.row.execution_status));
    assert.match(html, /별도 native guard 판정<\/div><div class="value">null · 산정값 없음/);
    assert.match(html, /기존 행의 run 메타데이터 일부는 미기록/);
    assert.doesNotMatch(html, /별도 native guard 판정<\/div><div class="value">PUBLISH</);
  }
  for (const binding_status of ['MISSING', 'INVALID', 'NO_PLAN_PROVIDED']) {
    const html = ui.renderRecoveryNative({binding_status, verification_scope: 'FILE_AND_BASE_BINDING_ONLY'}, context);
    assert.ok(html.includes(binding_status)); assert.doesNotMatch(html, /별도 native guard 판정<\/div>/);
  }
});

test('native foreign run·typed ID·scope·카운터·권한 모순은 guard 표시를 막는다', () => {
  const edits = [x => {x.context.post_id = '101';}, x => {x.context.recovery_native_export_manifest.binding_status = 'MISMATCH';},
    x => {x.context.recovery_native_export_manifest.summary.run_id = 'foreign';}, x => {x.view.aggregate.base_run.publication_scope_id = 'bad';},
    x => {x.view.aggregate.rows[0].native.publication_scope_id = x.view.aggregate.base_run.publication_scope_id;},
    x => {x.view.aggregate.public_apply = true;}, x => {x.view.aggregate.rows[0].native.actual_external_call_count = 1;},
    x => {x.view.aggregate.rows[0].provider.guard_status = 'PUBLISH';}, x => {x.view.aggregate.rows[0].native.receipt_sha256 = null;},
    x => {x.view.aggregate.rows[0].input_index = true;}, x => {x.view.aggregate.counts.input_count = 4;},
    x => {x.view.aggregate.counts.client_http_invocations = 0;}, x => {x.view.aggregate.counts.states.SKIPPED = 0;},
    x => {x.view.aggregate.rows[2].native = x.view.aggregate.rows[0].native;}];
  for (const edit of edits) {
    const x = nativeViewFixture(); edit(x);
    const html = ui.renderRecoveryNative(x.view, x.context);
    assert.match(html, /연결이 맞지 않아 판정을 표시하지 않습니다/);
    assert.doesNotMatch(html, /별도 native guard 판정<\/div>/);
  }
});

test('native 참조·객체 사유의 HTML은 escape하고 임의 파일 링크를 만들지 않는다', () => {
  const {view, context} = nativeViewFixture();
  view.row.reason_codes = [{message: '<script>bad()</script>'}];
  view.row.native_receipt_ref.path = '<img src=x onerror=bad()>';
  const html = ui.renderRecoveryNative(view, context);
  assert.match(html, /&lt;script&gt;/); assert.match(html, /&lt;img/);
  assert.doesNotMatch(html, /<script>|<img|<a\s|href=/);
});

test('WAL 재생 owner와 새 export 불일치는 유지하면서 native 전체 분모와 새 판정을 표시한다', () => {
  const {view, context} = nativeViewFixture();
  const newRow = view.aggregate.rows[0], replayRow = {...view.aggregate.rows[2], input_index: 1,
    reason_codes: ['BASE_PUBLICATION_REPLAY_NO_CAPTURE']};
  newRow.input_index = 2;
  view.aggregate.rows = [replayRow, newRow]; view.aggregate.base_run.input_count = 2;
  view.aggregate.counts = {...view.aggregate.counts, input_count: 2, client_http_invocations: 5,
    actual_external_call_count: 0, states: Object.fromEntries(Object.keys(view.aggregate.counts.states).map(s =>
      [s, ['COMPLETED_NATIVE_IO', 'NOT_EXECUTED'].includes(s) ? 1 : 0]))};
  context.recovery_native_export_manifest.summary.input_post_count = 2;
  context.run_manifest = {binding_status: 'MISMATCH', reason_codes: ['RUN_ID_MISMATCH'], summary: {}};
  const runContext = {...context}; delete runContext.post_id;
  const whole = ui.renderRecoveryNative(view, runContext);
  assert.match(whole, /전체 입력 수<\/div><div class="value">2</);
  assert.match(whole, /BASE_PUBLICATION_REPLAY_NO_CAPTURE/);
  assert.match(whole, /별도 native guard 판정<\/div><div class="value">PUBLISH</);
  assert.match(whole, /기본 manifest 연결<\/div><div class="value">MISMATCH</);
  assert.match(whole, /현재 export 파일 연결<\/div><div class="value">BOUND</);
  view.row = replayRow; context.post_id = replayRow.post_id; context.run_meta = {run_id: 'prior-wal-owner'};
  const replay = ui.renderRecoveryNative(view, context);
  assert.match(replay, /prior-wal-owner/); assert.match(replay, /native-current/);
  assert.match(replay, /별도 native guard 판정<\/div><div class="value">null · 산정값 없음/);
  assert.doesNotMatch(replay, /별도 native guard 판정<\/div><div class="value">PUBLISH</);
  context.recovery_native_export_manifest.summary.publication_scope_id = 'c'.repeat(64);
  assert.match(ui.renderRecoveryNative(view, context), /연결이 맞지 않아 판정을 표시하지 않습니다/);
});

test('불완전 native 영수증이 없으면 알려진 provider 호출을 전체 합계로 대체하지 않는다', () => {
  const {view, context} = nativeViewFixture();
  const row = view.aggregate.rows[4]; row.provider = {...view.aggregate.rows[1].provider};
  view.row = row; context.post_id = row.post_id;
  const html = ui.renderRecoveryNative(view, context);
  assert.match(html, /provider만의 client 호출 수<\/div><div class="value">1</);
  assert.match(html, /client HTTP 누적 호출 수<\/div><div class="value">null · 산정값 없음/);
  assert.match(html, /실제 외부 누적 호출 수<\/div><div class="value">null · 산정값 없음/);
  view.aggregate.counts.client_http_invocations = 7;
  assert.match(ui.renderRecoveryNative(view, context), /연결이 맞지 않아 판정을 표시하지 않습니다/);
});

test('native 행 성공과 마지막 batch 제어 실패를 별도로 표시하고 보고서 결속을 확인한다', () => {
  const {view, context} = nativeViewFixture(), a = view.aggregate, row = a.rows[0];
  a.rows = [row]; a.base_run.input_count = 1; context.recovery_native_export_manifest.summary.input_post_count = 1;
  a.counts = {...a.counts, input_count: 1, client_http_invocations: 5, actual_external_call_count: 0,
    states: Object.fromEntries(Object.keys(a.counts.states).map(s => [s, s === 'COMPLETED_NATIVE_IO' ? 1 : 0]))};
  a.batch_report_ref = {path: '<img src=x onerror=bad()>/batch.json', sha256: 'c'.repeat(64), bytes: 2048};
  a.batch = {schema_version: 'recovery_native_batch_summary_v1', status: 'INCOMPLETE',
    reason_codes: ['BATCH_TIME_EXHAUSTED'], data_kind: 'TEST_SYNTHETIC', receipt_sha256: 'd'.repeat(64),
    policy_sha256: a.base_run.policy_sha256, counts: {input_count: 1, NOT_EXECUTED: 0, RUNNING: 0,
      COMPLETED_NATIVE_IO: 1, INCOMPLETE: 0, client_http_invocations: 5, actual_external_calls: 0},
    budget: {reserved_rows: 1, reserved_calls: 10, reserved_response_bytes: 4096, reserved_elapsed_ms: 100,
      observed_elapsed_ms: 101, refunds: 0, time_scope: 'THROUGH_FINAL_DRAIN_CONTROL_OBSERVATION',
      report_publication_io_in_time_scope: false, total_ram_bytes: null},
    public_apply: false, publication_authority: false, central_db_write: false,
    actual_quality_evaluated: false, formal_kpi_status: 'NOT_ESTIMABLE'};
  const before = JSON.stringify(view), html = ui.renderRecoveryNative(view, context);
  assert.match(html, /batch 최종 제어 상태<\/div><div class="value">INCOMPLETE</);
  assert.match(html, /BATCH_TIME_EXHAUSTED/);
  assert.match(html, /별도 native guard 판정<\/div><div class="value">PUBLISH</);
  assert.match(html, /마지막 제어 검사까지 측정한 시간 ms<\/div><div class="value">101</);
  assert.match(html, /보고서 발행 시간 포함<\/div><div class="value">false</);
  assert.match(html, /예약량은 실제 사용량이 아닙니다/); assert.match(html, /&lt;img/);
  assert.doesNotMatch(html, /<img|href=/); assert.equal(JSON.stringify(view), before);
  for (const edit of [x => {x.batch_report_ref = null;}, x => {x.batch.policy_sha256 = 'b'.repeat(64);},
    x => {x.batch.status = 'COMPLETED';}, x => {x.batch.counts.input_count = 2;},
    x => {x.batch.budget.report_publication_io_in_time_scope = true;}]) {
    const copy = JSON.parse(before); edit(copy.aggregate);
    assert.match(ui.renderRecoveryNative(copy, context), /연결이 맞지 않아 판정을 표시하지 않습니다/);
  }
});

test('live native 상세가 비면 요약에 남은 이전 성공을 삭제한다', () => {
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  const script = html.match(/function mergeLiveDetail\(summary, detail\) \{[\s\S]*?\n\}/)[0];
  const context = vm.createContext({summary: {post_id: 101, recovery_native_execution: nativeViewFixture().view,
    recovery_native_export_manifest: nativeViewFixture().context.recovery_native_export_manifest}});
  vm.runInContext(script, context);
  vm.runInContext('absent = mergeLiveDetail(summary, {post_id: 101}); missing = mergeLiveDetail(summary, {post_id: 101, recovery_native_execution: {binding_status: "MISSING"}})', context);
  assert.equal(Object.hasOwn(context.absent, 'recovery_native_execution'), false);
  assert.equal(Object.hasOwn(context.absent, 'recovery_native_export_manifest'), false);
  assert.equal(context.missing.recovery_native_execution.binding_status, 'MISSING');
});

test('native 진행은 재접속·중복·역순을 처리하고 기본 분석 카운터를 건드리지 않는다', () => {
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  const panel = {textContent: ''}, context = vm.createContext({document: {getElementById: () => panel}});
  vm.runInContext(html.slice(html.indexOf('let lastNativeProgress = null;'), html.indexOf('// ─── Event Handlers')), context);
  const event = {schema_version: 'native_recovery_progress_v1', run_id: 'run', publication_scope_id: 'a'.repeat(64),
    policy_sha256: 'b'.repeat(64), sequence: 1, status: 'RUNNING', total: 3, processed: 1,
    completed: 0, not_executed: 1, incomplete: 0, aggregate_ref: null};
  context.value = event; assert.equal(vm.runInContext('renderNativeProgress(value)', context), true);
  const first = panel.textContent;
  for (const update of [{sequence: 0}, {sequence: 2, run_id: 'other'}, {sequence: 2, processed: 0},
    {sequence: 2, status: 'COMPLETED'}, {sequence: 2, policy_sha256: 'bad'}]) {
    context.value = {...event, ...update}; assert.equal(vm.runInContext('renderNativeProgress(value)', context), false);
    assert.equal(panel.textContent, first);
  }
  context.value = {...event, sequence: 2, status: 'COMPLETED', processed: 3, completed: 1, incomplete: 1,
    aggregate_ref: {path: 'view.json', sha256: 'c'.repeat(64), bytes: 100}};
  assert.equal(vm.runInContext('renderNativeProgress(value)', context), true);
  assert.match(panel.textContent, /3\/3 · COMPLETED/);
  context.value = {...event, sequence: 3}; assert.equal(vm.runInContext('renderNativeProgress(value)', context), false);
  vm.runInContext('renderNativeProgress(null, true)', context); assert.equal(panel.textContent, '');
  context.value = event; assert.equal(vm.runInContext('renderNativeProgress(value)', context), true);
});

test('실제 native HTTP mock→저장→live/history API 자료를 같은 renderer로 표시한다',
  {skip: !process.env.NATIVE_UI_READBACK}, () => {
    const payload = JSON.parse(fs.readFileSync(process.env.NATIVE_UI_READBACK, 'utf8'));
    const before = JSON.stringify(payload);
    assert.deepEqual(payload.live.recovery_native_execution, payload.history.recovery_native_execution);
    for (const context of [payload.live, payload.history]) {
      const view = context.recovery_native_execution;
      assert.equal(view.binding_status, 'BOUND');
      const rendered = ui.renderRecoveryNative(view, context);
      assert.match(rendered, /별도 native guard 판정<\/div><div class="value">(?:PUBLISH|HOLD)</);
      assert.match(rendered, /GUARD_NOT_EVALUATED/); assert.match(rendered, /TEST_DOUBLE/);
      assert.match(rendered, /native 포함 실제 외부 호출 수<\/div><div class="value">0</);
      assert.match(rendered, /원격 호출 확인<\/div><div class="value">UNKNOWN</);
    }
    assert.equal(JSON.stringify(payload), before);
  });

function providerViewFixture() {
  const sha = 'a'.repeat(64), context = {post_id: 101, run_manifest: {binding_status: 'BOUND',
    summary: {run_id: 'provider-export', publication_scope_id: 'source-scope'}}};
  const view = {binding_status: 'BOUND', verification_scope: 'FILE_AND_BASE_BINDING_ONLY', reason_codes: [], report: {
    schema_version: 'recovery_provider_report_v1', verification_scope: 'SOURCE_JOURNAL_AND_RESPONSE_READBACK',
    execution_status: 'PROVIDER_EVIDENCE_STORED', guard_status: 'GUARD_NOT_EVALUATED',
    data_kind: 'TEST_SYNTHETIC', transport_mode: 'TEST_DOUBLE', actual_external_call_count: 0,
    client_http_invocations: 1, remote_provider_dispatch_count: null, remote_provider_dispatch_status: 'UNKNOWN',
    public_apply: false, publication_authority: false, central_db_write: false, formal_kpi_status: 'NOT_ESTIMABLE',
    plan_sha256: sha, report_sha256: sha, base: {post_id: 101, input_index: 1, export_run_id: 'provider-export',
      base_attempt_run_id: 'original-wal-owner', publication_scope_id: 'source-scope', input_count: 2},
    budget: {reservations_consumed: 1}, input_count: 2,
    input_rows: [{input_index: 1, post_id: 101, state: 'PROVIDER_EVIDENCE_STORED'},
      {input_index: 2, post_id: '202', state: 'NO_PLAN_PROVIDED'}],
    request_receipts: [{request_id: 'targeted-search-1', reservation_id: 'reservation-1', request_sha256: sha, status: 'SUCCESS',
      finalization_recorded: true, actual_external_call_count: 0, client_http_invocations: 1, observed_response_bytes: 90,
      response_ref: {path: 'responses/' + sha + '.bin', sha256: sha, bytes: 90},
      transport_ref: {path: 'responses/' + sha + '.json', sha256: sha, bytes: 1000}, transport_receipt_sha256: sha}],
  }};
  return {view, context};
}

test('provider 근거 수집과 공개 guard 미평가·원격 횟수 미확정을 구분한다', () => {
  const {view, context} = providerViewFixture(), before = JSON.stringify(view);
  const html = ui.renderRunContext({...context, recovery_provider_execution: view});
  for (const value of ['provider 응답 근거 저장', 'GUARD_NOT_EVALUATED', 'FILE_AND_BASE_BINDING_ONLY',
    'TEST_SYNTHETIC', 'TEST_DOUBLE', '합성 자료 또는 시험 전송 기록', 'UNKNOWN', 'NO_PLAN_PROVIDED',
    'original-wal-owner', 'provider-export', 'NOT_ESTIMABLE']) assert.ok(html.includes(value), value);
  assert.match(html, /client HTTP 호출 수<\/div><div class="value">1</);
  assert.match(html, /원격 내부 provider 호출 수<\/div><div class="value">null · 산정값 없음/);
  assert.match(html, /실제 외부 호출 수<\/div><div class="value">0</);
  assert.match(html, /공개 권한<\/div><div class="value">false</);
  assert.equal(JSON.stringify(view), before);
});

test('provider 미확정 발송의 null을 0회로 바꾸지 않는다', () => {
  const {view, context} = providerViewFixture(), report = view.report;
  report.transport_mode = 'HTTPX_SINGLE_REQUEST'; report.data_kind = 'SOURCE_BACKED';
  report.execution_status = 'INCOMPLETE_DISPATCH'; report.input_rows[0].state = 'INCOMPLETE_DISPATCH';
  report.actual_external_call_count = null; report.client_http_invocations = null;
  report.request_receipts[0] = {...report.request_receipts[0], status: 'INCOMPLETE_DISPATCH',
    finalization_recorded: false, response_ref: null, transport_ref: null, transport_receipt_sha256: null,
    observed_response_bytes: null, actual_external_call_count: null, client_http_invocations: null};
  const html = ui.renderRecoveryProvider(view, context);
  assert.match(html, /발송 여부·종결 미확정/);
  assert.match(html, /실제 외부 호출 수<\/div><div class="value">null · 산정값 없음/);
  assert.match(html, /client HTTP 호출 수<\/div><div class="value">null · 산정값 없음/);
  assert.doesNotMatch(html, /provider 응답 근거 저장/);
});

test('provider 현재 행·manifest·schema·권한 모순은 성공 표시를 만들지 않는다', () => {
  const edits = [x => {x.context.post_id = '101';}, x => {x.context.run_manifest.binding_status = 'MISMATCH';},
    x => {x.context.run_manifest.summary.run_id = 'original-wal-owner';},
    x => {x.context.run_manifest.summary.publication_scope_id = 'foreign';},
    x => {x.view.report.guard_status = 'APPROVED';}, x => {x.view.report.public_apply = true;},
    x => {x.view.report.publication_authority = true;}, x => {x.view.report.central_db_write = true;},
    x => {x.view.report.actual_external_call_count = false;}, x => {x.view.report.remote_provider_dispatch_count = 0;},
    x => {x.view.report.actual_external_call_count = 1;}, x => {x.view.report.report_sha256 = null;},
    x => {x.view.report.schema_version = 'recovery_execution_readback_v1';},
    x => {x.view.report.input_rows[0].state = 'NO_PLAN_PROVIDED';},
    x => {x.view.report.request_receipts[0].response_ref = null;},
    x => {x.view.report.request_receipts[0].finalization_recorded = false;}];
  for (const edit of edits) {
    const x = providerViewFixture(); edit(x);
    const html = ui.renderRecoveryProvider(x.view, x.context);
    assert.match(html, /실행 상태를 표시할 수 없습니다/);
    assert.doesNotMatch(html, /provider 응답 근거 저장|original-wal-owner/);
  }
  for (const binding_status of ['MISSING', 'INVALID', 'NO_PLAN_PROVIDED']) {
    const {view, context} = providerViewFixture(); view.binding_status = binding_status;
    const html = ui.renderRecoveryProvider(view, context);
    assert.doesNotMatch(html, /PROVIDER_EVIDENCE_STORED|targeted-search-1/);
  }
  assert.match(ui.renderRecoveryProvider(undefined), /provider 기록 미기록/);
});

test('provider 원시 응답을 표시하지 않고 유효한 요청 ID 문자열을 escape한다', () => {
  const {view, context} = providerViewFixture();
  view.report.request_receipts[0].request_id = '<img src=x onerror=bad()>';
  view.report.request_receipts[0].payload = {secret: 'RAW_RESPONSE_DO_NOT_RENDER'};
  const html = ui.renderRecoveryProvider(view, context);
  assert.match(html, /&lt;img/); assert.doesNotMatch(html, /<img |RAW_RESPONSE_DO_NOT_RENDER/);
});

test('provider 요청별 호출·bytes·참조와 상위 합계 모순을 거절한다', () => {
  const changes = [
    r => {r.client_http_invocations = 0;}, r => {r.actual_external_call_count = 1;},
    r => {r.transport_mode = 'NOT_STARTED';}, r => {r.input_count = 1;},
    r => {r.request_receipts[0].client_http_invocations = 0; r.client_http_invocations = 0;},
    r => {r.request_receipts[0].client_http_invocations = true;},
    r => {r.request_receipts[0].actual_external_call_count = 1;},
    r => {r.request_receipts[0].observed_response_bytes = 91;},
    r => {r.request_receipts[0].response_ref.bytes = 89;},
    r => {r.request_receipts[0].response_ref.path = 'responses/foreign.bin';},
    r => {r.request_receipts[0].response_ref.sha256 = 'bad';},
    r => {r.request_receipts[0].response_ref.extra = true;},
    r => {r.request_receipts[0].transport_ref = null;},
    r => {r.request_receipts[0].transport_ref.path = 'responses/' + 'b'.repeat(64) + '.json';},
    r => {r.request_receipts[0].transport_ref.bytes = false;},
    r => {r.request_receipts[0].transport_receipt_sha256 = null;},
    r => {r.request_receipts[0].request_sha256 = null;},
    r => {r.request_receipts[0].reservation_id = '';},
    r => {r.request_receipts[0].status = 'FAILED';},
    r => {r.request_receipts.push({...r.request_receipts[0]});},
  ];
  for (const change of changes) {
    const {view, context} = providerViewFixture(); change(view.report);
    const html = ui.renderRecoveryProvider(view, context);
    assert.match(html, /실행 상태를 표시할 수 없습니다/);
    assert.doesNotMatch(html, /provider 응답 근거 저장|targeted-search-1/);
  }
  const {view, context} = providerViewFixture();
  view.report.transport_mode = 'HTTPX_SINGLE_REQUEST'; view.report.data_kind = 'SOURCE_BACKED';
  view.report.actual_external_call_count = 1; view.report.request_receipts[0].actual_external_call_count = 1;
  assert.match(ui.renderRecoveryProvider(view, context), /provider 응답 근거 저장/);
  view.report.request_receipts[0].actual_external_call_count = 0;
  assert.doesNotMatch(ui.renderRecoveryProvider(view, context), /provider 응답 근거 저장/);
});

test('provider 미시작·실패·terminal 저장 후 미최종화 상태의 분모와 합계를 보존한다', () => {
  const make = status => {
    const x = providerViewFixture(); x.view.report.execution_status = status;
    x.view.report.input_rows[0].state = status; return x;
  };
  const waiting = make('NOT_STARTED');
  waiting.view.report.transport_mode = 'NOT_STARTED'; waiting.view.report.request_receipts = [];
  waiting.view.report.client_http_invocations = 0;
  assert.match(ui.renderRecoveryProvider(waiting.view, waiting.context), /NOT_STARTED · 미시작/);
  const failed = make('PROVIDER_REQUEST_FAILED');
  failed.view.report.request_receipts[0].status = 'HTTP_ERROR';
  assert.match(ui.renderRecoveryProvider(failed.view, failed.context), /provider 요청 실패/);
  const incomplete = make('INCOMPLETE_DISPATCH');
  incomplete.view.report.request_receipts[0].status = 'INCOMPLETE_DISPATCH';
  incomplete.view.report.request_receipts[0].finalization_recorded = false;
  const html = ui.renderRecoveryProvider(incomplete.view, incomplete.context);
  assert.match(html, /발송 여부·종결 미확정/); assert.match(html, /client HTTP 호출 수<\/div><div class="value">1</);
});

test('실제 provider workflow의 저장·판독 자료를 현재 행에 결속해 표시한다',
  {skip: !process.env.PROVIDER_UI_READBACK}, () => {
    const payload = JSON.parse(fs.readFileSync(process.env.PROVIDER_UI_READBACK, 'utf8'));
    const view = payload.bound, row = payload.row, base = view.report.base;
    assert.equal(view.binding_status, 'BOUND');
    assert.equal(view.report.execution_status, 'PROVIDER_EVIDENCE_STORED');
    const context = {...row, run_manifest: {binding_status: 'BOUND', summary: {
      run_id: base.export_run_id, publication_scope_id: base.publication_scope_id}}};
    const before = JSON.stringify(payload);
    const html = ui.renderRecoveryProvider(view, context);
    assert.match(html, /provider 응답 근거 저장/);
    assert.match(html, /GUARD_NOT_EVALUATED/); assert.match(html, /NO_PLAN_PROVIDED/);
    assert.match(html, /TEST_DOUBLE/); assert.match(html, /원격 내부 호출 확인<\/div><div class="value">UNKNOWN</);
    assert.match(html, /client HTTP 호출 수<\/div><div class="value">1</);
    assert.match(html, /실제 외부 호출 수<\/div><div class="value">0</);
    assert.match(ui.renderRunContext({...context, recovery_provider_execution: view}), /provider 응답 근거 저장/);
    assert.equal(JSON.stringify(payload), before);
  });

test('live 상세 응답에 provider 기록이 없으면 이전 요약의 성공을 재사용하지 않는다', () => {
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  const match = html.match(/function mergeLiveDetail\(summary, detail\) \{[\s\S]*?\n\}/);
  assert.ok(match);
  const context = vm.createContext({});
  vm.runInContext(match[0], context);
  const old = providerViewFixture().view;
  context.summary = {post_id: 101, recovery_provider_execution: old};
  vm.runInContext('absent = mergeLiveDetail(summary, {post_id: 101}); missing = mergeLiveDetail(summary, {post_id: 101, recovery_provider_execution: {binding_status: "MISSING"}})', context);
  assert.equal(Object.hasOwn(context.absent, 'recovery_provider_execution'), false);
  assert.equal(context.missing.recovery_provider_execution.binding_status, 'MISSING');
});

function generalInferenceFixture() {
  const digest = 'a'.repeat(64), flags = {publication_authority: false, public_apply: false, central_db_write: false, action_applied: false};
  const shared = {mode: 'SHADOW', post_id: 99001, graph_sha256: digest, capture_sha256: digest,
    bundle_sha256: digest, input_snapshot_sha256: digest, ...flags,
    binding: {run_id: 'run-new', input_index: 2, post_id: 99001, attempt_id: 'attempt-new', publication_scope_id: 'scope-new', scope: 'ATTEMPT_LOCAL_OBSERVATION'}};
  const pair = {value: {schema_version: 'candidate_reranker_inference_runtime_v1', ...shared,
    status: 'TEMPERATURE_APPLIED_BOUND_INFERENCE', score_replay_verified: true,
    verification_scope: 'CURRENT_SOURCE_R2_MODEL_REPLAY_AND_FITTED_TEMPERATURE',
    inference: {schema_version: 'candidate_inference_temperature_receipt_v1', mode: 'SHADOW', scope: 'GENERAL_INPUT_SHADOW',
      status: 'TEMPERATURE_APPLIED_BOUND_INFERENCE', post_id: 99001, probability_scope: 'BOUNDED_PINNED_R2_CORPUS',
      evaluation_split: null, truth_status: 'UNJUDGED_NOT_ASSIGNED', actual_quality_evaluated: false,
      graph_sha256: digest, capture_sha256: digest, model_sha256: digest, base_model_sha256: digest, scorer_sha256: digest,
      calibration_artifact_sha256: digest, raw_receipt_sha256: digest, policy_sha256: digest, ...flags,
      calibration_manifest_sha256: digest, training_split_manifest_sha256: digest,
      scorer_summary_sha256: digest, corpus_sha256: digest, temperature: 2,
      event_probabilities: [{label: 'r2-a', probability_mass: 0, probability_scale: 1000, probability: 0},
        {label: '__NIL__', probability_mass: 1000, probability_scale: 1000, probability: 1}],
      selected_label: '__NIL__', selected_error_probability: 0, nil_probability: 1, action: 'ASSERT_NIL'}},
    capture: {schema_version: 'candidate_inference_capture_ref_v1', ...shared, status: 'SAVED',
      artifact: {path: 'candidate_inference_captures/example.json', sha256: digest, bytes: 100}}};
  pair.context = {post_id: 99001, run_manifest: {binding_status: 'BOUND', summary: {
    run_id: 'run-new', publication_scope_id: 'scope-new', candidate_inference_policy: {
      schema_version: 'candidate_inference_policy_v1', mode: 'SHADOW', status: 'AVAILABLE',
      bundle_sha256: digest, corpus_sha256: digest, model_sha256: digest,
      calibration: JSON.parse(JSON.stringify(pair.value.inference))}}}};
  return pair;
}

test('실제 pipeline·저장·live/history API 판독 자료의 일반 입력 확률을 표시한다',
  {skip: !process.env.INFERENCE_UI_READBACK}, () => {
    const payload = JSON.parse(fs.readFileSync(process.env.INFERENCE_UI_READBACK, 'utf8'));
    for (const detail of [payload.live, payload.history]) {
      assert.equal(detail.run_manifest.binding_status, 'BOUND');
      const html = ui.renderCandidateInference(detail.run_meta.candidate_reranker_inference, detail.run_meta.candidate_inference_capture, detail);
      assert.match(html, /연결된 일반 입력 사건 확률/);
      assert.match(ui.renderRunContext(detail), /일반 입력 교정 정책/);
      assert.match(html, /UNJUDGED_NOT_ASSIGNED/);
    }
  });

test('일반 입력의 저장·모델 검산·행 결속을 함께 만족할 때만 확률을 표시한다', () => {
  const {value, capture, context} = generalInferenceFixture();
  const html = ui.renderCandidateInference(value, capture, context);
  assert.match(html, /연결된 일반 입력 사건 확률/);
  assert.match(html, /UNJUDGED_NOT_ASSIGNED/);
  assert.match(html, /FROZEN 평가 배정이나 실제 정확도 보증이 아닙니다/);
  assert.match(html, /SHADOW 선택 오류확률<\/div><div class="value">0</);
  assert.match(html, /공개 권한<\/div><div class="value">false</);
});

test('미실행·저장 실패·다른 행·부분 확률은 일반 입력 성공 표를 만들지 않는다', () => {
  const changes = [
    x => {x.value.status = 'NOT_EXECUTED';}, x => {x.capture.status = 'NOT_AVAILABLE';},
    x => {x.value.score_replay_verified = 'true';}, x => {x.capture.binding = {...x.capture.binding, attempt_id: 'stale'};},
    x => {x.capture.post_id = '99001';}, x => {x.value.inference.event_probabilities[0].probability_mass = 2;},
    x => {x.value.inference.event_probabilities = null;}, x => {x.value.inference.public_apply = true;},
    x => {x.value.inference.selected_error_probability = .5;}, x => {x.value.inference.model_sha256 = null;},
    x => {x.value.inference.evaluation_split = 'FROZEN_HOLDOUT';}, x => {x.capture.artifact = null;},
    x => {x.context.post_id = '99001';}, x => {x.context.run_manifest.summary.run_id = 'foreign';},
    x => {x.context.run_manifest.binding_status = 'MISMATCH';}, x => {x.value.inference.calibration_manifest_sha256 = null;},
    x => {x.value.inference.training_split_manifest_sha256 = null;}, x => {x.value.inference.scorer_summary_sha256 = null;},
    x => {x.value.inference.corpus_sha256 = null;}, x => {x.value.inference.temperature = 0;},
  ];
  for (const change of changes) {
    const x = generalInferenceFixture(); change(x);
    const html = ui.renderCandidateInference(x.value, x.capture, x.context);
    assert.doesNotMatch(html, /연결된 일반 입력 사건 확률/);
    assert.match(html, /확률 표시 조건을 충족하지 못했습니다/);
  }
  assert.match(ui.renderCandidateInference(null, null), /교정 기록이 저장되지 않았습니다/);
});

test('일반 입력 정책과 capture 경로는 HTML로 실행하지 않고 live·history 공용 표시를 사용한다', () => {
  const {value, capture, context} = generalInferenceFixture(); capture.artifact.path = '<img src=x onerror=alert(1)>';
  const html = ui.renderCandidateInference(value, capture, context);
  assert.doesNotMatch(html, /<img src=x/); assert.match(html, /&lt;img src=x/);
  const policy = ui.renderRunContext({run_manifest: {binding_status: 'BOUND', summary: {
    candidate_inference_policy: {mode: 'SHADOW', status: 'AVAILABLE', calibration: {temperature: 2}, actual_quality_evaluated: false}}}});
  assert.match(policy, /일반 입력 교정 정책/); assert.match(policy, /temperature/);
  const index = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  assert.match(index, /renderCandidateInference\(d\.run_meta\?\.candidate_reranker_inference, d\.run_meta\?\.candidate_inference_capture, d\)/);
});

function recoveryViewFixture() {
  return {binding_status: 'BOUND', verification_scope: 'FILE_AND_BASE_BINDING_ONLY', reason_codes: [], report: {
    schema_version: 'recovery_execution_readback_v1', verification_status: 'VERIFIED_LOCAL_CONTRACT',
    execution_status: 'COMPLETED_SIMULATION', execution_mode: 'LOCAL_SIMULATION_ONLY', data_kind: 'SYNTHETIC_CONTRACT_ONLY',
    actual_external_call_count: 0, tokens: null, price: null, formal_kpi_status: 'NOT_ESTIMABLE',
    public_apply: false, publication_authority: false, central_db_write: false,
    base: {input_index: 1, post_id: 42, base_attempt_run_id: 'base-attempt', publication_scope_id: 'base-scope'},
    plan_sha256: 'plan-fingerprint', binding_sha256: 'binding-fingerprint', report_sha256: 'report-fingerprint',
    journal: {event_count: 6, sha256: 'journal-fingerprint'}, input_count: 2, selected_base_count: 1, attempt_count: 1,
    consumed_simulated_dispatches: 1, consumed_action_count: 1, consumed_elapsed_ms: 12,
    pending_finalization_count: 0, open_call_count: 0,
    budget_observation_scope: 'THROUGH_ATTEMPT_TERMINAL_DURABLE_READBACK', finalization_persistence_in_budget: false,
    attempts: [{recovery_attempt_id: 'synthetic-attempt', recovery_session_id: 'synthetic-session',
      status: 'COMPLETED_SIMULATION', terminal_recorded: true, terminal_candidate_status: 'COMPLETED_SIMULATION',
      finalization_recorded: true, reason_codes: [], reserved_dispatches: 1, last_elapsed_ms: 12,
      candidate_output: {sha256: 'candidate-fingerprint'}, output: {sha256: 'output-fingerprint'}}],
    input_rows: [{input_index: 1, post_id: 42, plan_provided: true, state: 'COMPLETED_SIMULATION', attempt_count: 1},
      {input_index: 2, post_id: 43, plan_provided: false, state: 'NO_PLAN_PROVIDED', attempt_count: 0}],
    limitations: ['SYNTHETIC_CONTRACT_ONLY', 'ONE_EXPLICIT_PLAN', 'NO_ACTUAL_RECOVERY_QUALITY', 'NO_ACTUAL_PRICE_MEASUREMENT'],
  }};
}

test('현재 한 줄 사유를 구역과 항목으로 나누고 OCR·검색 참조를 보존한다', () => {
  const reason = "[판정 요약] - 판정: 관련 - discussion_type: review - 검색 요약: 2건 [엔진경고 1건] [원문 해석] - 제목: 작품 - 특별편 - 본문 요약: [이미지 OCR] 제목 [E001] [전문가별 판단] - Verifier: anchor=title_mention [미확정 사유] - 근거 부족 [후보 제목] - 후보 A [최종 종합] - 미확정 유지 [범위 분리] - is_novel_related=true - title_resolution_allowed=false";
  const sections = ui.parseReason(reason);
  assert.deepEqual(sections.map(s => s.title), ['판정 요약', '원문 해석', '전문가별 판단', '미확정 사유', '후보 제목', '최종 종합', '범위 분리']);
  assert.equal(sections[0].lines.length, 3);
  assert.equal(sections[1].lines[0], '- 제목: 작품 - 특별편');
  assert.ok(sections[1].lines[1].includes('[이미지 OCR] 제목 [E001]'));
  assert.equal(sections.at(-1).lines.length, 2);
  const html = ui.renderReason(reason);
  assert.match(html, /웹소설 관련 여부/);
  assert.match(html, />false</);
  // 구역 카드는 바로 읽히고, 같은 내용인 원문은 하나만 접어 둔다.
  const records = elementsByClass(html, 'raw-record');
  assert.equal(records.length, 1);
  assert.equal(records[0].open, false);
  assert.equal(records[0].inner, '<summary>판정 사유 원문</summary><pre>' + ui.safeLink('', reason) + '</pre>');
  assert.match(withoutRawRecords(html), /본문 요약<\/dt><dd>\[이미지 OCR\] 제목 \[E001\]/);
  assert.equal(elementsByClass(ui.renderReason(reason, { raw: false }), 'raw-record').length, 0);
});

test('알 수 없는 독립 구역과 구형 자유 서술 사유를 누락하지 않는다', () => {
  assert.deepEqual(ui.parseReason('자유 서술\r\n[새로운 점검]\r\n추가 근거').map(s => s.title), ['판정 설명', '새로운 점검']);
  assert.match(ui.renderReason('오래된 단일 문장 사유'), /오래된 단일 문장 사유/);
  assert.match(ui.renderReason(''), /저장된 판정 사유가 없습니다/);
});

test('현재 identity의 false·0·미확정 상태와 출처를 화면에 보존한다', () => {
  const data = { is_novel_related: true, title_resolution_allowed: false, search_health: { accepted: 0 }, search_evidence_catalog: [{ eid: 'E001', title: '작품', url: 'https://example.com/work', snippet: '<img src=x onerror=alert(1)>' }] };
  const original = JSON.stringify(data);
  const html = ui.renderIdentity(data);
  assert.match(html, /제목 확정 허용/);
  assert.match(html, />false</);
  assert.match(html, />0</);
  assert.match(html, /검색 근거 · 1건/);
  assert.ok(!html.includes('<img'));
  assert.equal(JSON.stringify(data), original);
  assert.equal(ui.safeLink('javascript:alert(1)', '출처'), '출처');
});

test('공식 URL 보류와 독립 검색 출처 링크를 순서에 관계없이 구분한다', () => {
  const heldUrl = 'https://example.com/novel/123';
  const unrelatedUrl = 'https://example.net/review';
  const evidence = [
    { eid: 'E001', title: '별칭 근거', purpose: 'alias_bridge_search', url: heldUrl },
    { eid: 'E002', title: '공식 후보 검토', purpose: 'official_title_verify', url: heldUrl },
    { eid: 'E003', title: '독립 감상', purpose: 'review', url: unrelatedUrl },
  ];
  for (const items of [evidence, [...evidence].reverse()]) {
    const identity = {
      search_evidence_catalog: items,
      publish_ledger: {
        candidate_preservation: { official_url: heldUrl },
        public_publish: { official_url: null },
      },
    };
    const before = JSON.stringify(identity);
    const html = ui.renderIdentity(identity);
    assert.equal((html.match(/href="https:\/\/example\.com\/novel\/123"/g) || []).length, 2);
    assert.equal((html.match(/검토 출처 · 공식 작품 URL 미확정/g) || []).length, 2);
    assert.match(html, /href="https:\/\/example\.net\/review"/);
    assert.equal(JSON.stringify(identity), before);

    identity.publish_ledger.public_publish.official_url = heldUrl;
    const published = ui.renderIdentity(identity);
    assert.equal((published.match(/href="https:\/\/example\.com\/novel\/123"/g) || []).length, 2);
    assert.doesNotMatch(published, /검토 출처 · 공식 작품 URL 미확정/);
  }
});

test('서로 다른 시간·워커 접두사와 새 단계를 인식한다', () => {
  const rows = ui.parseLogs([
    '[12:00:00.100|W0] Gatekeeper 분석 시작',
    '[12:00:01.100][W1] Critic 분석 시작',
    '[12:00:02.100|W0] [llm-stream] 토큰 생성',
    '[12:00:03.100|W1] [WARN] 검색 실패',
    '[12:00:04.100|W0] VLM 이미지 처리',
    '[12:00:05.100|W0] [OK] Post 7 완료',
  ]);
  assert.equal(rows[2].stage, 'gatekeeper');
  assert.equal(rows[3].stage, 'critic');
  assert.equal(rows[3].category, 'warning');
  assert.equal(rows[4].stage, 'vlm');
  assert.equal(rows[5].category, 'result');
  assert.deepEqual(ui.parseLogs(['Post ID: 7', '제목: 예시', 'Post 7 token usage']).map(row => row.stage),
    ['input', 'input', 'result']);
  assert.equal(ui.parseLogs(['[WARN] 재시도'])[0].category, 'warning');
  assert.equal(ui.parseLogs(['[12:00:01.000|W0] [ERR] 요청 시간 초과'])[0].category, 'warning');
  assert.equal(ui.parseLogs(['\u2705 Post 7 완료'])[0].category, 'result');
  const midComplete = ui.parseLogs(['[12:00:05.100|W0] [Pipeline] [OK] Post 7 완료 (1.2s, 1 iterations)'])[0];
  assert.equal(midComplete.stage, 'result');
  assert.equal(midComplete.category, 'result');
  const searchTitled = ui.parseLogs([
    '[13:52:28.100|W5] Search 검색 결과 수신',
    '[13:52:28.862|W5]       제목: 검색 결과 제목 예시',
  ]);
  assert.equal(searchTitled[0].stage, 'search');
  assert.equal(searchTitled[1].stage, 'search');
  assert.match(ui.renderLogs(rows), /반론 검토/);
});

test('여러 줄 JSON은 한 기록으로 묶어 펼쳐 보이고 문자열·큰 정수·원문은 보존한다', () => {
  const lines = ['[12:00:00|W0] Decoder 시작', '{', '  "id": 9007199254740993,', '  "value": ["괄호 } 와 \\"따옴표\\"", false, 1.00]', '}', '[12:00:01|W0] 완료'];
  // 유효한 이스케이프 문자열을 실제 JSON으로 구성한다.
  lines[3] = '  "value": ["괄호 } 와 \\"따옴표\\"", false, 1.00]'.replaceAll('\\\\', '\\');
  const records = ui.parseLogs(lines);
  assert.equal(records.length, 3);
  assert.equal(records[1].category, 'json');
  assert.equal(records[1].start, 2);
  assert.equal(records[1].end, 5);
  assert.match(records[1].pretty, /9007199254740993/);
  assert.match(records[1].pretty, /1\.00/);
  assert.deepEqual(records.flatMap(record => record.lines), lines);
  const html = ui.renderLogs(records);
  assert.match(html, /class="log-kind">JSON</);
  assert.match(html, /9007199254740993/);
});

test('잘리거나 깨진 JSON 다음의 일반 로그와 원문 줄을 잃지 않는다', () => {
  for (const lines of [
    ['{', '  "incomplete": [', '[12:00:01|W1] [WARN] 연결 실패'],
    ['{', 'invalid json', '}', '[12:00:01] 다음 단계'],
    ['[', '  1,', '  2'],
  ]) {
    const records = ui.parseLogs(lines);
    assert.deepEqual(records.flatMap(record => record.lines), lines);
    const rendered = ui.renderLogs(records);
    for (const line of lines) assert.ok(rendered.includes(line.replaceAll('"', '&quot;').replace(/^\[12:00:01(?:\|W1)?\] /, '')), line);
  }
});

test('접두사가 있는 JSON과 배열도 표시하고 HTML을 실행하지 않는다', () => {
  const records = ui.parseLogs(['[12:00:00|W0] {"text":"<script>evil()</script>","v":[0,false]}', '[1,2,3]']);
  assert.equal(records[0].category, 'json');
  assert.equal(records[1].category, 'json');
  assert.ok(!ui.renderLogs(records).includes('<script>'));
  assert.ok(!ui.renderReason('[판정 요약] - 제목: <script>evil()</script>').includes('<script>'));
});

test('완료 로그에 기록한 판정 사유는 구역별로 묶고 다음 결과 필드는 분리한다', () => {
  const lines = ['[12:00:00|W0]    reason: [판정 요약]', '[12:00:00|W0]            - 판정: 관련', '[12:00:00|W0]            [범위 분리]', '[12:00:00|W0]            - title_resolution_allowed=false', '[12:00:00|W0]    unanimous: True'];
  const records = ui.parseLogs(lines);
  assert.equal(records.length, 2);
  assert.equal(records[0].category, 'result');
  assert.equal(records[0].lines.length, 4);
  assert.deepEqual(records.flatMap(record => record.lines), lines);
  const html = ui.renderLogs(records);
  assert.match(html, /class="log-reason-title">판정 사유</);
  assert.match(html, /제목 확정 허용/);
});

// hybrid-m3 워커 로그의 실제 형식을 줄인 합성 자료다.
const hybridLogLines = [
  '='.repeat(70), '[W0][3158/9991] Agentic Pipeline 시작', '='.repeat(70), 'Post ID: 42', '제목: 예시', '', '─'.repeat(70),
  '[19:36:50.959][llm-stream] verifier 토큰 생성 시작...',
  '[llm_http_admission] {"active": 2, "event": "ACQUIRED", "limit": 2, "queue_ms": 11734.0, "transport_id": "a1"}',
  '[llm_http_admission] {"event": "RELEASED", "http_ms": 2453.0, "transport_id": "a1"}',
  '[19:37:06.064][llm-usage] ── verifier ──', '  prompt_tokens: 2992', '  completion_tokens: 107', '  total_tokens: 3099',
  '  elapsed: 2.58s', '  response_tok/s: 41.45', '  prompt_tok/s: 1159.03',
  '[mcp_search_admission] {"query": "실패한 <b>마법사</b>", "queue_wait_ms": 0.0, "http_status": 200, "error_type": null, "http_elapsed_ms": 1610.0}',
  '', '[W0] Result (post_id=42):', '   is_relevant: True', '   title: 실패한 마법사', '   confidence: High', '   reason: 근거 확인', '',
];

test('hybrid-m3 결과·LLM·검색 줄을 제 종류로 분류하고 원문은 한 줄도 바꾸지 않는다', () => {
  const records = ui.parseLogs(hybridLogLines);
  assert.deepEqual(records.flatMap(record => record.lines), hybridLogLines);
  const find = text => records.find(record => record.lines[0].includes(text));
  assert.equal(find('Post ID: 42').stage, 'input');
  for (const text of ['Result (post_id=42)', 'is_relevant:', 'title: 실패한', 'confidence:', 'reason:']) {
    assert.equal(find(text).stage, 'result', text);
    assert.equal(find(text).category, 'result', text);
  }
  for (const text of ['"ACQUIRED"', '"RELEASED"', 'prompt_tokens:', 'completion_tokens:', 'total_tokens:',
    'elapsed:', 'response_tok/s:', 'prompt_tok/s:']) assert.equal(find(text).category, 'llm', text);
  assert.equal(find('mcp_search_admission').category, 'search');
  // 실제로 실패한 검색 요청은 주의·오류에 남긴다.
  assert.equal(ui.parseLogs(['[mcp_search_admission] {"query": "x", "http_status": null, "error_type": "ReadTimeout"}'])[0].category, 'warning');
  const raw = ui.renderLogs(records, { raw: true });
  assert.equal((raw.match(/class="log-record/g) || []).length, hybridLogLines.length);
  assert.doesNotMatch(raw, /log-rule|log-admission-raw|LLM 슬롯 확보/);
  assert.ok(raw.includes('<pre>' + '='.repeat(70) + '</pre>'));
});

test('정리 보기는 빈 줄을 빼고 구분선을 선으로 바꾸며 요청 기록의 요약과 원문을 함께 보인다', () => {
  const html = ui.renderLogs(ui.parseLogs(hybridLogLines));
  assert.equal((html.match(/<hr class="log-rule">/g) || []).length, 3);
  assert.doesNotMatch(html, /<pre>\s*<\/pre>|={10}|─{10}/);
  // 첫 구분선만 있는 묶음에는 머리글이 없다.
  assert.ok(html.startsWith('<hr class="log-rule"><details class="log-stage" open>'));
  assert.match(html, /LLM 슬롯 확보 · 대기 11\.7초<span class="log-admission-raw">\[llm_http_admission\] \{&quot;active&quot;: 2/);
  assert.match(html, /LLM 응답 완료 · HTTP 2\.5초<span class="log-admission-raw">/);
  assert.match(html, /검색 슬롯 확보 · 대기 0\.0초 · HTTP 200 · 응답 1\.6초 · 검색어 실패한 &lt;b&gt;마법사&lt;\/b&gt;</);
  assert.doesNotMatch(html, /<b>마법사/);
  // 읽을 수 없는 JSON과 모르는 이벤트는 요약 없이 원문만 안전하게 표시한다.
  for (const line of ['[llm_http_admission] {"event": <img src=x>}', '[llm_http_admission] {"event": "FUTURE"}', '[mcp_search_admission] 끊김']) {
    const shown = ui.renderLogs(ui.parseLogs([line]), { grouped: false });
    assert.doesNotMatch(shown, /log-admission-raw|<img/, line);
    assert.ok(shown.includes('<pre>' + line.replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;') + '</pre>'), line);
  }
  assert.match(ui.renderLogs(ui.parseLogs(['', ' '])), /조건에 맞는 로그가 없습니다/);
});

test('닫는 줄이 빠진 JSON은 뒤에 오는 결과·요청 기록·구분선을 삼키지 않는다', () => {
  // 서버의 로그 간격 제한으로 JSON의 중간이나 닫는 괄호가 빠진 메모리 로그다.
  const tail = ['[mcp_search_admission] {"query": "x", "queue_wait_ms": 0.0, "http_status": 200}', '='.repeat(70),
    '[llm_http_admission] {"event": "RELEASED", "http_ms": 2531.0}', '  prompt_tokens: 2917', '[W0] Result (post_id=42):',
    '[W0][7/9991] Agentic Pipeline 시작', 'Post ID: 43'];
  for (const broken of [['{'], ['{', '  "role": "닫히지 않은 문자열']]) for (const next of tail) {
    const lines = [...broken, next, ...tail];
    const records = ui.parseLogs(lines);
    assert.deepEqual(records.flatMap(record => record.lines), lines);
    assert.deepEqual(records[0].lines, broken, next);
    assert.deepEqual(records.slice(-7).map(record => record.category), ['search', 'stage', 'llm', 'llm', 'result', 'stage', 'stage']);
    const card = ui.renderWorkerLogTail(lines);
    assert.doesNotMatch(card, /={10}/);
    assert.match(card, /LLM 응답 완료 · HTTP 2\.5초/);
  }
  // 정상 JSON의 문자열 값에 같은 문구가 있어도 한 기록으로 유지한다.
  const whole = ['{', '  "a": "Result (post_id=42):",', '  "prompt_tokens": 3,', '  "b": "=========="', '}'];
  assert.equal(ui.parseLogs(whole).length, 1);
  assert.equal(ui.parseLogs(whole)[0].category, 'json');
});

test('작업자 카드는 빈 줄과 구분선을 먼저 빼고 정해진 기록 수를 실제 내용으로 채운다', () => {
  const lines = Array.from({ length: 30 }, (_, i) => [`[W0] 기록 ${i}`, '', '='.repeat(70)]).flat();
  const html = ui.renderWorkerLogTail(lines, { tailLines: 90, maxRecords: 20 });
  assert.deepEqual([...html.matchAll(/<pre>기록 (\d+)<\/pre>/g)].map(match => Number(match[1])), Array.from({ length: 20 }, (_, i) => i + 10));
  assert.equal((html.match(/class="log-record/g) || []).length, 20);
  assert.doesNotMatch(html, /log-rule/);
  assert.match(ui.renderWorkerLogTail(['', '='.repeat(70)]), /아직 로그가 없습니다/);
});

test('로그는 긴 기록·JSON 응답·긴 판정 사유를 접지 않고 처음부터 펼쳐 보인다', () => {
  const longText = '가'.repeat(1200);
  const lines = [
    `[12:00:00.000|W2] 검색 결과 ${longText} 끝`,
    '[12:00:01.000|W2] {', ...Array.from({ length: 20 }, (_, i) => `  "k${i}": ${i},`), '  "last": true', '}',
    '[12:00:02.000|W2]    reason: [판정 요약]',
    ...Array.from({ length: 14 }, (_, i) => `[12:00:02.000|W2]            - 근거${i}: 값${i}`),
  ];
  const records = ui.parseLogs(lines);
  assert.deepEqual(records.map(record => record.category), ['search', 'json', 'result']);
  // 단계별 묶음, 전체 흐름, 작업자 카드가 모두 같은 규칙을 따른다.
  for (const html of [ui.renderLogs(records), ui.renderLogs(records, { grouped: false }), ui.renderWorkerLogTail(lines)]) {
    assert.doesNotMatch(html, /<details class="(?:log-record|reason-more)|펼치기/);
    assert.ok(html.includes(`검색 결과 ${longText} 끝`));
    assert.match(html, /&quot;k19&quot;: 19,\n  &quot;last&quot;: true/);
    assert.match(html, /class="log-reason-title">판정 사유</);
    assert.match(html, /근거13<\/dt><dd>값13/);
  }
});

function logView(lines) {
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, { value: id === 'log-view-mode' ? 'pretty' : '', textContent: '', innerHTML: '',
      scrollTop: 0, dataset: {}, replaceChildren(child) { this.child = child; } });
    return elements.get(id);
  };
  const document = { getElementById: get, querySelectorAll: () => [], createElement: () => ({}) };
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  const start = html.indexOf('function renderLogLines()');
  const end = html.indexOf('function closeLogModal()', start);
  const context = vm.createContext({ document, DashboardPresentation: ui, _logRawLines: lines, _logRecords: [],
    _logParsedSource: null, _logFilter: 'all', _logPage: 0, _logExport: ui.logExportPayload({ lines }, { postId: 42 }), LOG_PAGE_SIZE: 200 });
  vm.runInContext(html.slice(start, end), context);
  return { context, get, render: () => vm.runInContext('renderLogLines()', context) };
}

test('로그 종류 필터와 검색을 함께 적용하고 페이지·원문 전환도 유지한다', () => {
  const lines = Array.from({ length: 450 }, (_, i) => `[12:00:00|W0] ${i % 2 ? '[llm-stream]' : '검색'} 항목 ${i}`);
  const view = logView(lines);
  view.render();
  assert.equal(view.get('log-page-label').textContent, '1 / 3쪽');
  vm.runInContext('changeLogPage(1)', view.context);
  assert.equal(view.get('log-page-label').textContent, '2 / 3쪽');
  view.context._logFilter = 'llm';
  view.get('log-search').value = '항목 101';
  vm.runInContext('resetLogPage()', view.context);
  assert.equal(view.get('log-modal-count').textContent, '1 / 450줄');
  assert.ok(!view.get('log-modal-body').innerHTML.includes('항목 100'));
  view.get('log-view-mode').value = 'raw';
  view.render();
  assert.match(view.get('log-modal-body').innerHTML, /\[12:00:00\|W0\] \[llm-stream\] 항목 101/);
});

test('큰 JSON의 원문 페이지는 200줄로 제한하며 검색 결과가 없으면 빈 상태를 표시한다', () => {
  const lines = ['[', ...Array.from({ length: 800 }, (_, i) => `  ${i}${i < 799 ? ',' : ''}`), ']'];
  const view = logView(lines);
  view.get('log-view-mode').value = 'raw';
  view.render();
  assert.equal(view.get('log-page-label').textContent, '1 / 5쪽');
  assert.equal((view.get('log-modal-body').innerHTML.match(/class="log-record/g) || []).length, 200);
  view.get('log-search').value = '없는 문자열';
  view.render();
  assert.match(view.get('log-modal-body').innerHTML, /조건에 맞는 로그가 없습니다/);
  assert.equal(view.get('log-page-prev').disabled, true);
  assert.equal(view.get('log-page-next').disabled, true);
});

test('JSON 보기는 필터와 페이지에 관계없이 받은 원문 전체를 텍스트로 표시한다', () => {
  const lines = ['한글', '', '  "id": 999999999999999999', '<script>활성화 금지</script>'];
  const view = logView(lines);
  view.context._logFilter = 'llm';
  view.context._logPage = 8;
  view.get('log-search').value = '없는 문자열';
  view.get('log-view-mode').value = 'json';
  view.render();
  assert.equal(view.get('log-modal').dataset.logView, 'json');
  const shown = view.get('log-modal-body').child;
  assert.equal(shown.className, 'log-json-preview');
  assert.deepEqual(JSON.parse(shown.textContent).lines, lines);
  assert.equal(view.get('log-modal-count').textContent, '4줄');
});

test('로그 JSON에서 게시글, 실행 이력 끝부분, 캐시의 결속과 범위를 구분한다', () => {
  const lines = ['처리 본문'];
  const memory = ui.logExportPayload({ source: 'memory', post_id: 17, lines }, { postId: 17, liveRunId: 'live' });
  assert.deepEqual(memory, { schema_version: 'expert_dashboard_log_v1', scope: 'post', post_id: 17, run_id: 'live',
    source: 'memory', cached: false, truncated: true, line_count: 1, lines });
  const legacyCache = ui.logExportPayload({ source: 'memory', lines }, { postId: 17, liveRunId: 'different', cached: true });
  assert.equal(legacyCache.run_id, null);
  assert.equal(legacyCache.cached, true);
  assert.equal(ui.logExportPayload(memory, { postId: 17, cached: true }).run_id, 'live');
  const file = ui.logExportPayload({ source: 'expert_run_20261125_142459_593586_W1.log', lines }, { postId: 17 });
  assert.equal(file.run_id, '20261125_142459_593586');
  assert.equal(file.truncated, null);
  const tail = ui.logExportPayload({ run_id: 'old-run', truncated: false, lines: Array(500).fill(lines[0]) },
    { postId: 17, runTail: true, liveRunId: 'live' });
  assert.equal(tail.scope, 'run_tail');
  assert.equal(tail.post_id, null);
  assert.equal(tail.run_id, 'old-run');
  assert.equal(tail.truncated, true);
  assert.equal(ui.logExportPayload({ post_id: 19, lines }, { postId: 17 }), null);
  assert.equal(ui.logExportPayload({ lines: [] }, { postId: 17 }), null);
  assert.equal(ui.logExportPayload({ lines: [null] }, { postId: 17 }), null);
});

test('HTML 안의 전체 스크립트가 파싱된다', () => {
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  for (const [, script] of html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g)) new vm.Script(script);
});

test('사유와 메모를 동시에 보존하고 구형 notes-only·긴 메모도 분리한다', () => {
  const identity = { reason: '작품을 질문한다.', reason_lines: ['대체 사유는 선택하지 않음'] };
  const analysis = { notes: '작가의 반응을 분석한다. <script>bad()</script>' };
  const before = JSON.stringify({ identity, analysis });
  const html = ui.renderExplanation(identity, analysis);
  assert.match(html, /작품을 질문한다/);
  assert.match(html, /작가의 반응을 분석한다/);
  assert.match(html, /판정 사유/);
  assert.match(html, /분석 메모/);
  assert.doesNotMatch(html, /대체 사유는 선택하지 않음|<script>/);
  assert.equal(JSON.stringify({ identity, analysis }), before);
  const old = ui.renderExplanation({}, {}, '과거 메모');
  assert.match(old, /저장된 판정 사유가 없습니다/);
  assert.match(old, /과거 메모/);
  // 근거 14개는 접지 않고 모두 보여 준다. 판정 사유 원문과 메모는 접어 두되 끝까지 남긴다.
  const long = ui.renderExplanation({ reason: ['[판정 요약]', ...Array.from({ length: 14 }, (_, i) => `- 근거${i}: 값${i}`)].join('\n') }, { notes: '가'.repeat(1001) });
  const visible = withoutRawRecords(long);
  for (let i = 0; i < 14; i++) assert.ok(visible.includes(`근거${i}</dt><dd>값${i}</dd>`), String(i));
  assert.doesNotMatch(visible, /<details|펼치기|가가/);
  const records = elementsByClass(long, 'raw-record');
  assert.deepEqual(records.map(record => [record.inner.match(/^<summary>([^<]*)/)[1], record.open]),
    [['판정 사유 원문', false], ['분석 메모', false]]);
  assert.match(records[0].inner, /- 근거13: 값13<\/pre>$/);
  assert.equal(records[1].inner, '<summary>분석 메모</summary><pre>' + '가'.repeat(1001) + '</pre>');
});

test('판정 사유 원문과 메모를 기술 진단에 따로 배치해도 빠지거나 겹치지 않는다', () => {
  const identity = { reason: '사유 <b>원문</b>' }, analysis = { notes: '별도 메모' };
  const cards = ui.renderExplanation(identity, analysis, undefined, { includeDiagnostics: false });
  const diagnostics = ui.renderDiagnostics(identity, analysis);
  assert.equal(elementsByClass(cards, 'raw-record').length, 0);
  assert.doesNotMatch(cards, /별도 메모/);
  assert.deepEqual(elementsByClass(diagnostics, 'raw-record').map(record => record.open), [false, false]);
  assert.match(diagnostics, /사유 &lt;b&gt;원문&lt;\/b&gt;[\s\S]*별도 메모/);
  // 옵션 없이 부르는 구형 화면에는 예전처럼 한 번에 반환한다.
  assert.equal(ui.renderExplanation(identity, analysis), cards + diagnostics);
  assert.equal(ui.renderDiagnostics({}, {}), '');
});

test('증강 분석·이미지별 제목, OCR, 화면 요약과 중첩 값은 HTML로 해석되지 않는다', () => {
  const identity = {
    reason_lines: ['[판정 요약]', '별칭 일치'], evidence: {source_text: '원문 <img>'},
    work_attribution: {tier: 'tier1_auto'}, product_tier: {tier: 'tier2_review', first_episode_badge_eligible: false},
    image_evidence_catalog: [
      {eid: 'IMG1', image_kind: '본문 <svg>', visible_title_verbatim: '제목 & 1',
        ocr_text: '대사 <script>', visual_summary: '장면 </article>'},
      {eid: 'IMG2', ocr_text: '다음 이미지', url: 'javascript:alert(1)'},
    ],
  };
  const analysis = {community_augmentation: {
    discourse_role: 'primary_story', discussion_type: '감상', spoiler_level: 'major',
    topic_summary: '탈출 & 반전', story_elements: ['드래곤', '방탈출'], characters: ['이준', '<img onerror=bad>'],
    scene_or_dialogue_summary: '열쇠를 찾는 대화', captured_excerpt_highlights: ['첫 발췌', {quote: '<iframe>'}],
    reader_reaction_summary: '결말에 놀람', micro_tags: ['놀라움'], sentiment_profile: {sentiment: '긍정', pacing: '빠름', drift_risk: 0},
  }};
  const result = ui.renderExplanation(identity, analysis);
  for (const text of ['별칭 일치', '원문 &lt;img&gt;', '작품 귀속 · 자동 판정', '상품 등급 · 검토 대상', '첫 화 배지 · 비대상',
    '작품 내용·장면 논의', '토론 유형 · 감상', '스포일러 · 중대', '탈출 &amp; 반전', '>드래곤<', '>방탈출<', '>이준<',
    '&lt;img onerror=bad&gt;', '열쇠를 찾는 대화', '첫 발췌', '&lt;iframe&gt;', '결말에 놀람', '>놀라움<',
    '긍정', '빠름', '이탈 위험</dt><dd>0', '이미지·OCR 근거 · 2건', '본문 &lt;svg&gt;', '제목 &amp; 1',
    '대사 &lt;script&gt;', '장면 &lt;/article&gt;', '다음 이미지']) assert.ok(result.includes(text), text);
  assert.doesNotMatch(result, /<img|<svg|<iframe|<script|javascript:|\[object Object\]/);
});

test('증강 전용 관측 유형과 분석 공통 필드를 구분하고 실패 시 대체 결과임을 밝힌다', () => {
  const result = ui.renderExplanation({discussion_type:'general'}, {
    community_augmentation:{observed_discussion_type:'trope_discussion',spoiler_level:'mild'},
    sentiment_profile:{sentiment:'Mixed'}, micro_tags:['풍자'],
  });
  assert.match(result,/토론 유형 · 소재·클리셰 토론/);
  assert.match(result,/스포일러 · 경미/);
  assert.match(result,/풍자/);
  assert.match(result,/Mixed/);
  assert.doesNotMatch(result,/일반 토론|증강 분석 실패/);
  const fallback = ui.renderExplanation({}, {community_augmentation:{enrichment_status:'failed_fallback',spoiler_level:'unknown'}});
  assert.match(fallback,/증강 분석 실패/);
  assert.match(fallback,/증강 내용 분석 미기록/);
});

test('기존 1만 건·Wave 50의 UEV 메모는 원문 대조를 식별 카드에, 담화 역할과 핵심 주제를 증강 카드에 한 번씩 표시한다', () => {
  const notes = 'hybrid_m3 elapsed=3s; uev_discourse=primary_story; uev_topic=방탈출 속 이준; uev_compare=글:방탈출 | 공식:괴담 동아리; uev_confirmed';
  for (const result of [ui.renderExplanation({}, {notes}), ui.renderExplanation({}, {}, notes)]) {
    const cards = analysisCards(result), visible = withoutRawRecords(result);
    assert.match(cards.identity, /원문과 공식 정보 대조<\/dt><dd>글:방탈출 \| 공식:괴담 동아리<\/dd>/);
    assert.doesNotMatch(cards.identity, /담화 역할|작품 내용·장면 논의|핵심 주제|방탈출 속 이준/);
    assert.match(cards.aug, /담화 역할 · 작품 내용·장면 논의/);
    assert.match(cards.aug, /<h4>핵심 주제 요약<\/h4><p class="rationale-prose">방탈출 속 이준<\/p>/);
    assert.doesNotMatch(cards.aug, /원문과 공식 정보 대조|글:방탈출/);
    // 접어 둔 메모 원문을 빼면 세 값은 화면 전체에서 한 번씩만 나온다.
    for (const text of ['글:방탈출 | 공식:괴담 동아리', '작품 내용·장면 논의', '방탈출 속 이준']) assert.equal(countOf(visible, text), 1, text);
    assert.doesNotMatch(visible, /uev_|elapsed=|소재 · 설정|등장인물|스포일러|첫 화 배지/);
    assert.ok(elementsByClass(result, 'raw-record').some(record => record.inner.includes(notes)));
  }
  assert.match(ui.renderExplanation({reason_lines:['uev_discourse=primary_work_meta']}), /연재·휴재·플랫폼 메타/);
  assert.match(ui.renderExplanation({discussion_type:'general'}, {micro_tags:[], sentiment_profile:{}}), /증강 내용 분석 미기록/);
  for (const analysis of [{micro_tags:['소재']}, {sentiment_profile:{sentiment:'중립'}}]) {
    assert.doesNotMatch(ui.renderExplanation({}, analysis), /증강 내용 분석 미기록/);
  }
});

test('식별 근거의 후보 번호는 단일 확정작만 작품명으로 바꾸고 복수·미확정 후보는 번호로 구별한다', () => {
  const title = '별의 등대';
  const prose = (reason, identity, analysis) =>
    textsByClass(analysisCards(ui.renderExplanation({ ...identity, reason }, analysis)).identity, 'rationale-prose').join('\n');
  const resolved = { identity_state: 'resolved_title', work_resolution: 'resolved', novel_identity: { official_title: title } };
  const unresolved = { ...resolved, identity_state: 'unresolved_title', work_resolution: 'unresolved' };
  for (const [reason, expected] of [
    ['c1이 원문과 일치한다', '「별의 등대」(c1)이 원문과 일치한다'],
    ['후보 c12를 채택했다. c12의 작가도 같다', '후보 「별의 등대」(c12)를 채택했다. 「별의 등대」(c12)의 작가도 같다'],
    // 기호가 둘 이상이면 어느 쪽이 확정작인지 모르므로 작품명을 붙이지 않는다.
    ['c1과 후보 c2를 비교하고 c10은 제외했다', '1번 후보(c1)과 2번 후보(c2)를 비교하고 10번 후보(c10)은 제외했다'],
  ]) assert.equal(prose(reason, resolved), expected);
  // 미확정 행에 후보 제목이 저장되어 있어도 확정 작품명처럼 쓰지 않는다.
  assert.equal(prose('c1이 유력하지만 후보 c2도 남는다', unresolved), '1번 후보(c1)이 유력하지만 2번 후보(c2)도 남는다');
  assert.equal(prose('후보 c1이 유력하다', unresolved), '1번 후보(c1)이 유력하다');
  assert.equal(prose('후보 c1이 유력하다', { ...resolved, novel_identity: { official_title: '-' } }), '1번 후보(c1)이 유력하다');
  // 다른 낱말의 일부, 원문에 나온 대문자 표기, 범위를 벗어난 번호는 그대로 둔다.
  const literal = 'abc1 c1_meta c1a xc2 C4 c0 c01 c100';
  for (const identity of [resolved, unresolved]) assert.equal(prose(literal, identity), literal);
  assert.equal(prose('abc1과 c1_meta는 두고 c1만 바꾼다', resolved), 'abc1과 c1_meta는 두고 「별의 등대」(c1)만 바꾼다');
  // 작품명에 치환 기호나 태그가 있어도 문자 그대로 표시한다.
  assert.equal(prose('c1 일치', { ...resolved, novel_identity: { official_title: "$& $1 <b>별</b>" } }), '「$&amp; $1 &lt;b&gt;별&lt;/b&gt;」(c1) 일치');
});

test('후보 번호 치환은 구역으로 나눈 사유와 근거 전용 필드에도 적용하고 원문·인용·입력은 바꾸지 않는다', () => {
  const identity = { identity_state: 'resolved_title', novel_identity: { official_title: '별의 등대' },
    reason: '[판정 요약] - 채택: c1 일치 [최종 종합] - 결론: 후보 c1 확정', evidence: { source_text: '댓글의 c1 표기' } };
  const analysis = { notes: '메모의 c1' }, before = JSON.stringify([identity, analysis]);
  const result = ui.renderExplanation(identity, analysis), card = analysisCards(result).identity;
  assert.match(card, /<dt title="채택">채택<\/dt><dd>「별의 등대」\(c1\) 일치<\/dd>/);
  assert.match(card, /<dd>후보 「별의 등대」\(c1\) 확정<\/dd>/);
  assert.match(card, /원문 인용<\/dt><dd>댓글의 c1 표기<\/dd>/);
  assert.deepEqual(textsByClass(result, 'raw-record'), ['<summary>판정 사유 원문</summary><pre>' + identity.reason + '</pre>',
    '<summary>분석 메모</summary><pre>메모의 c1</pre>']);
  // 근거 전용 필드가 있으면 구형 사유 대신 문단으로 보여 주고, 구형 사유는 접어 둔 원문에만 남긴다.
  const augmented = { ...analysis, community_augmentation: { identification_rationale: '작가 표기가 같다.\n c1만 조건에 맞는다. <script>bad()</script>' } };
  const next = ui.renderExplanation(identity, augmented), cards = analysisCards(next);
  assert.deepEqual(textsByClass(cards.identity, 'rationale-prose'),
    ['작가 표기가 같다.', '「별의 등대」(c1)만 조건에 맞는다. &lt;script&gt;bad()&lt;/script&gt;']);
  assert.doesNotMatch(cards.identity, /채택|최종 종합|판정 요약/);
  assert.doesNotMatch(cards.aug, /작가 표기가 같다|조건에 맞는다/);
  assert.ok(textsByClass(next, 'raw-record')[0].includes(identity.reason));
  // 빈 값이나 문자열이 아닌 근거는 구형 사유로 대체한다.
  for (const identification_rationale of ['', ' \n ', null, ['c1'], { text: 'c1' }]) {
    assert.equal(analysisCards(ui.renderExplanation(identity, { ...analysis, community_augmentation: { identification_rationale } })).identity, card);
  }
  assert.equal(JSON.stringify([identity, analysis]), before);
});

test('독자 평판과 반응은 내용이 같으면 한 번만, 다르면 둘 다 표시한다', () => {
  const boxes = fields => textsByClass(analysisCards(ui.renderExplanation({}, { community_augmentation: fields })).aug, 'reputation-box');
  const reputation = '1.5점대라는 혹평과 결말이 좋다는 호평이 함께 있다.';
  for (const reaction of [reputation, ' 1.5점대라는  혹평과\n결말이 좋다는 호평이 함께 있다', '1.5점대라는 혹평과, 결말이 좋다는 호평이 함께 있다!']) {
    const shown = boxes({ community_reputation_summary: reputation, reader_reaction_summary: reaction });
    assert.equal(shown.length, 1, reaction);
    assert.ok(shown[0].includes('<p>' + reputation + '</p>'), reaction);
  }
  // 숫자 사이의 부호만 달라도 뜻이 다르므로 합치지 않는다.
  for (const reaction of ['15점대라는 혹평과 결말이 좋다는 호평이 함께 있다.', '댓글은 <b>휴재</b>를 걱정한다.']) {
    const shown = boxes({ community_reputation_summary: reputation, reader_reaction_summary: reaction });
    assert.equal(shown.length, 2, reaction);
    assert.ok(shown[0].includes(reputation) && shown[1].includes('<p>' + ui.safeLink('', reaction) + '</p>'), reaction);
  }
  for (const fields of [{ community_reputation_summary: reputation }, { reader_reaction_summary: reputation },
    { community_reputation_summary: ' ', reader_reaction_summary: reputation }]) {
    assert.equal(countOf(boxes(fields).join(''), reputation), 1, JSON.stringify(fields));
  }
  assert.equal(boxes({ topic_summary: '주제' }).length, 0);
});

test('맥락 메모가 있는 인물만 이름 목록에서 빼고 이름 일부가 겹치는 인물은 남긴다', () => {
  const shown = (characters, character_notes) => {
    const { aug } = analysisCards(ui.renderExplanation({}, { community_augmentation: { characters, character_notes } }));
    return { names: textsByClass(aug, 'element-chip'),
      notes: elementsByClass(aug, 'character-note-list').flatMap(list => [...list.inner.matchAll(/<li>(.*?)<\/li>/gs)].map(match => match[1])) };
  };
  // "은달"의 메모가 이름이 겹치는 "은"을 가리면 안 된다. 메모 본문에 이름이 나와도 마찬가지다.
  assert.deepEqual(shown(['은', '은달'], ['은달: 은을 돕는 등대지기']),
    { names: ['은'], notes: ['<strong>은달:</strong> 은을 돕는 등대지기'] });
  assert.deepEqual(shown(['은달', '은'], ['은: 주인공']), { names: ['은달'], notes: ['<strong>은:</strong> 주인공'] });
  assert.deepEqual(shown(['은', '은달'], ['은: 주인공', '은달: 조력자']).names, []);
  // 띄어쓰기와 전각 쌍점만 다르면 같은 인물이다.
  assert.deepEqual(shown(['이 준', 'ANNA'], ['이준: 탐정', 'Ａnna：의뢰인']).names, []);
  // 누구의 메모인지 알 수 없는 문장은 이름을 가리지 않는다.
  assert.deepEqual(shown(['은', '은달'], ['은달과 은이 함께 나온다']), { names: ['은', '은달'], notes: ['은달과 은이 함께 나온다'] });
  assert.deepEqual(shown(['<img src=x>'], []), { names: ['&lt;img src=x&gt;'], notes: [] });
  assert.deepEqual(shown([], ['<b>은</b>: <script>bad()</script>']).notes, ['<strong>&lt;b&gt;은&lt;/b&gt;:</strong> &lt;script&gt;bad()&lt;/script&gt;']);
});

test('예상 검색 질의는 순서대로 모두 표시하고 벡터 문서는 같은 내용이면 하나만 접어 둔다', () => {
  const card = fields => analysisCards(ui.renderExplanation({}, { community_augmentation: { topic_summary: '주제', ...fields } })).aug;
  const queries = ['등대지기가 나오는 소설', '별의 등대 결말 평가', '<img src=x onerror=bad()>', '휴재 뒤 복귀한 작품'];
  const shown = card({ natural_search_queries: ['', ...queries, null, '  '] });
  assert.deepEqual(textsByClass(shown, 'query-chip'), queries.map(query => ui.safeLink('', query)));
  assert.doesNotMatch(shown, /<img/);
  const document = '작품명: 별의 등대\n주제: 귀환 <script>bad()</script>\n' + '긴 문서 '.repeat(600) + '마지막 문장';
  const documents = fields => elementsByClass(card(fields), 'vector-doc-details').map(item => {
    assert.equal(item.open, false);
    return item.inner.match(/^<summary>([^<]*)<\/summary><pre class="vector-doc-body">([^<]*)<\/pre>$/).slice(1);
  });
  // 줄바꿈과 앞뒤 공백만 다르면 같은 문서다.
  for (const vector_document of [document, ' ' + document.replaceAll('\n', '  ') + '\n']) {
    assert.deepEqual(documents({ search_index_text: document, vector_document }),
      [['벡터 검색 색인 문서 (search_index_text)', ui.safeLink('', document)]]);
  }
  assert.deepEqual(documents({ vector_document: document }), [['임베딩용 서술 문서 (vector_document)', ui.safeLink('', document)]]);
  assert.deepEqual(documents({ search_index_text: '색인 문서', vector_document: document }).map(([, text]) => text),
    ['색인 문서', ui.safeLink('', document)]);
  // v2 필드가 없는 구형 증강에는 빈 제목이나 상자를 만들지 않는다.
  const legacy = card({});
  assert.doesNotMatch(legacy, /예상 자연어 검색 질의|독자 평판|등장인물|vector-doc|query-chip|undefined|null/);
});

test('원글 주소는 저장된 URL을 먼저 쓰고 양의 정수 글 번호로만 새로 만든다', () => {
  const stored = 'https://gall.dcinside.com/board/view/?id=other&no=9&page=2#comment_1';
  assert.equal(ui.resolveSourcePostUrl({ url: ' ' + stored + ' ', gallery_id: 'novel', post_id: 12 }), stored);
  assert.equal(ui.resolveSourcePostUrl({ url: stored, post_id: -1 }), stored);
  for (const gallery_id of ['webnovel', 'aa &한글#?=']) for (const post_id of [1, 8323735, '12', '0012']) {
    const url = new URL(ui.resolveSourcePostUrl({ gallery_id, post_id }));
    assert.equal(url.origin + url.pathname, 'https://gall.dcinside.com/mgallery/board/view/');
    assert.deepEqual([...url.searchParams], [['id', gallery_id], ['no', String(post_id)]]);
    assert.equal(url.hash, '');
  }
  for (const post_id of invalidPostIds) assert.equal(ui.resolveSourcePostUrl({ gallery_id: 'novel', post_id }), '', JSON.stringify(post_id));
  for (const gallery_id of [undefined, null, '', '  ']) assert.equal(ui.resolveSourcePostUrl({ gallery_id, post_id: 12 }), '');
  for (const url of ['javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'data:text/html,<script>bad()</script>', '//evil.example/a', 'https://', 'https://a b']) {
    assert.equal(ui.resolveSourcePostUrl({ url }), '', url);
    assert.equal(ui.resolveSourcePostUrl({ url, gallery_id: 'novel', post_id: 12 }), 'https://gall.dcinside.com/mgallery/board/view/?id=novel&no=12', url);
  }
  for (const value of [undefined, null, 'text', []]) assert.equal(ui.resolveSourcePostUrl(value), '');
});

test('NSFW false와 결측·문자열 false를 혼동하지 않는다', () => {
  assert.equal(ui.nsfwLabel(true), 'true · NSFW 해당');
  assert.equal(ui.nsfwLabel(false), 'false · NSFW 해당 없음');
  for (const value of [undefined, null]) assert.match(ui.nsfwLabel(value), /미기록/);
  for (const value of ['false', 'true', 0, 1, {}, []]) {
    assert.match(ui.nsfwLabel(value), /형식 불일치/);
    assert.doesNotMatch(ui.nsfwLabel(value), /해당 없음/);
  }
});

test('NSFW 평가 출처가 없는 구형 payload는 기존 저장값 표시를 유지한다', () => {
  for (const value of [undefined, null, true, false, 'false', 'true', 0, 1, {}, []]) {
    assert.equal(ui.nsfwLabel(value, undefined), ui.nsfwLabel(value));
    assert.equal(ui.nsfwLabel(value, null), ui.nsfwLabel(value));
  }
});

test('NSFW 미평가와 모델 보고·규칙 양성을 구분하고 저장값을 바꾸지 않는다', () => {
  const cases = [
    {is_nsfw: false, nsfw_assessment_status: 'NOT_EVALUATED', expected: '미평가 · NSFW 여부 미확인'},
    {is_nsfw: false, nsfw_assessment_status: 'MODEL_REPORTED', expected: 'false · NSFW 해당 없음 · 모델 보고값'},
    {is_nsfw: true, nsfw_assessment_status: 'MODEL_REPORTED', expected: 'true · NSFW 해당 · 모델 보고값'},
    {is_nsfw: true, nsfw_assessment_status: 'SOURCE_RULE_POSITIVE', expected: 'true · NSFW 해당 · 규칙 양성'},
  ];
  const before = JSON.stringify(cases);
  for (const row of cases) assert.equal(ui.nsfwLabel(row.is_nsfw, row.nsfw_assessment_status), row.expected);
  assert.equal(JSON.stringify(cases), before);
  assert.doesNotMatch(ui.nsfwLabel(false, 'NOT_EVALUATED'), /해당 없음/);
});

test('알 수 없거나 모순된 NSFW 평가 상태와 boolean 문자열은 미확인으로 남긴다', () => {
  for (const status of ['', 'model_reported', 'MODEL_REPORTED ', true, false, 0, 1, [], {}, '<img src=x onerror=bad()>']) {
    assert.equal(ui.nsfwLabel(false, status), '상태 미확인 · NSFW 여부 미확인');
    assert.doesNotMatch(ui.nsfwLabel(true, status), /NSFW 해당|<img/);
  }
  for (const status of ['NOT_EVALUATED', 'MODEL_REPORTED', 'SOURCE_RULE_POSITIVE']) {
    for (const value of [undefined, null, 'false', 'true', 0, 1, [], {}, '<script>bad()</script>']) {
      assert.equal(ui.nsfwLabel(value, status), '형식 불일치 · NSFW 여부 미확인');
      assert.doesNotMatch(ui.nsfwLabel(value, status), /NSFW 해당|<script>/);
    }
  }
  assert.equal(ui.nsfwLabel(true, 'NOT_EVALUATED'), '상태 불일치 · NSFW 여부 미확인');
  assert.equal(ui.nsfwLabel(false, 'SOURCE_RULE_POSITIVE'), '상태 불일치 · NSFW 여부 미확인');
  assert.equal(ui.nsfwLabel(false, {toString() { throw new Error('DO_NOT_COERCE_STATUS'); }}),
    '상태 미확인 · NSFW 여부 미확인');
});

function nsfwReasonDisplayCases() {
  return [
    [false, 'MODEL_REPORTED', 'MODEL_BOOLEAN_REPORTED', '모델이 NSFW 여부를 보고했습니다.'],
    [true, 'MODEL_REPORTED', 'MODEL_BOOLEAN_REPORTED', '모델이 NSFW 여부를 보고했습니다.'],
    [true, 'SOURCE_RULE_POSITIVE', 'SOURCE_TEXT_RULE_POSITIVE', '원문 텍스트가 NSFW 규칙에 해당합니다.'],
    [true, 'SOURCE_RULE_POSITIVE', 'SOURCE_IMAGE_RULE_POSITIVE', '원문 이미지에서 확인한 정보가 NSFW 규칙에 해당합니다.'],
    [false, 'NOT_EVALUATED', 'NOISE_EARLY_RETURN_NO_MODEL_ASSESSMENT', '작품 분석이 조기 종료되어 모델의 NSFW 평가는 수행되지 않았습니다.'],
    [false, 'NOT_EVALUATED', 'NOISE_OUTPUT_WITHOUT_MODEL_ASSESSMENT', '작품 분석에서 제외됐으며 모델의 NSFW 평가값은 없습니다.'],
    [false, 'NOT_EVALUATED', 'MODEL_ASSESSMENT_MISSING_OR_INVALID', '모델의 NSFW 평가값이 없거나 형식이 올바르지 않습니다.'],
  ];
}

test('NSFW 평가 이유 여섯 값은 bool·상태와 맞을 때 한국어로 표시한다', () => {
  const cases = nsfwReasonDisplayCases(), before = JSON.stringify(cases);
  for (const [value, status, reason, expected] of cases) {
    assert.equal(ui.nsfwReasonLabel(value, status, reason), expected);
    assert.doesNotMatch(expected, /픽셀 확인|정답|KPI|안전 확인/);
  }
  assert.equal(JSON.stringify(cases), before);
});

test('NSFW 이유의 구형 누락·unknown·HTML·객체를 성공이나 원문 코드로 표시하지 않는다', () => {
  for (const reason of [undefined, null]) assert.equal(ui.nsfwReasonLabel(false, undefined, reason), '평가 사유 미기록');
  for (const reason of ['', 'FUTURE_REASON', 'SOURCE_IMAGE_RULE_POSITIVE ', 'constructor', 'toString',
    '<img src=x onerror=bad()>', true, false, 0, 1, [], {},
    {toString() {throw new Error('DO_NOT_COERCE_REASON');}}]) {
    assert.equal(ui.nsfwReasonLabel(true, 'SOURCE_RULE_POSITIVE', reason), '평가 사유 미확인');
  }
});

test('NSFW 이유는 누락·잘못된 bool·서로 다른 상태를 조합해 평가 성공을 만들지 않는다', () => {
  for (const [value, status, reason] of nsfwReasonDisplayCases()) {
    for (const wrongValue of [undefined, null, 'true', 'false', 0, 1, {}, []]) {
      assert.equal(ui.nsfwReasonLabel(wrongValue, status, reason), '평가 사유와 저장 상태가 일치하지 않습니다.');
    }
    for (const wrongStatus of [undefined, null, '', 'FUTURE_STATUS', ...['MODEL_REPORTED', 'SOURCE_RULE_POSITIVE', 'NOT_EVALUATED'].filter(x => x !== status)]) {
      assert.equal(ui.nsfwReasonLabel(value, wrongStatus, reason), '평가 사유와 저장 상태가 일치하지 않습니다.');
    }
    if (status !== 'MODEL_REPORTED') assert.equal(ui.nsfwReasonLabel(!value, status, reason), '평가 사유와 저장 상태가 일치하지 않습니다.');
  }
});

test('이력은 opaque key와 명시 모드만 사용하며 경로 이름으로 actual을 추론하지 않는다', () => {
  const a = { run_key: 'run-a', filename: 'result.json', relative_path: 'actual/a/result.json', completion_status: 'PARTIAL', post_count: 3 };
  const b = { ...a, run_key: 'run-b', relative_path: 'replay/b/result.json', completion_status: 'FINAL', execution_mode: 'REPLAY' };
  assert.equal(ui.historyRunSummary(a).key, 'run-a');
  assert.match(ui.historyRunSummary(a).mode, /UNKNOWN/);
  assert.equal(ui.historyRunSummary(b).mode, 'REPLAY');
  assert.match(ui.renderHistoryRun(a), /부분 저장/);
  assert.match(ui.renderHistoryRun(b), /최종 저장/);
  assert.match(ui.renderHistoryRun({ ...a, artifact_kind: 'COMPLETED_SUBSET' }), /완료 행 부분집합/);
  const escaped = ui.renderHistoryRun({ ...a, run_key: "'><script>bad()</script>", relative_path: '<img src=x>' });
  assert.doesNotMatch(escaped, /<script>|<img|onclick=/);
});

test('완료 표시는 산출물 마감과 전체 행 성공을 함께 확인하고 0행도 보존한다', () => {
  const complete = {terminal_artifacts_finalized: true, input_post_count: 2, completed_count: 2,
    flushed_count: 2, pending_count: 0, failed_count: 0};
  const before = JSON.stringify(complete);
  assert.deepEqual(ui.runCompletionSummary(complete, 'RESULT'), {state: 'COMPLETED', label: '처리 완료'});
  const html = ui.renderRunContext({run_manifest: {binding_status: 'BOUND', artifact_kind: 'RESULT', summary: complete}});
  assert.match(html, /완료 상태<\/div><div class="value">처리 완료</);
  assert.match(html, /종료 산출물 확정<\/div><div class="value">true</);
  assert.match(html, /실패 기록 수<\/div><div class="value">0</);
  assert.match(html, /처리 완료는 의미 판정·품질·KPI 승인을 뜻하지 않습니다/);
  assert.equal(ui.runCompletionSummary({...complete, input_post_count: 0, completed_count: 0, flushed_count: 0}).state, 'COMPLETED');
  assert.equal(JSON.stringify(complete), before);
});

test('종료 확정이 있어도 실패·대기·누락 행·저장 수 불일치는 성공으로 표시하지 않는다', () => {
  const complete = {terminal_artifacts_finalized: true, input_post_count: 2, completed_count: 2,
    flushed_count: 2, pending_count: 0, failed_count: 0};
  for (const [change, state] of [[{failed_count: 1}, 'FAILURES_RECORDED'], [{pending_count: 1}, 'INCOMPLETE'],
      [{completed_count: 1, flushed_count: 1}, 'INCOMPLETE'], [{flushed_count: 1}, 'INCOMPLETE']]) {
    const summary = {...complete, ...change};
    assert.equal(ui.runCompletionSummary(summary).state, state);
    const html = ui.renderRunContext({run_manifest: {binding_status: 'BOUND', summary}});
    assert.doesNotMatch(html, /완료 상태<\/div><div class="value">처리 완료</);
  }
  assert.match(ui.runCompletionSummary({...complete, failed_count: 1, terminal_artifacts_finalized: false}).label, /실패 기록 있음.*종료 미확정/);
});

test('미기록·잘못된 타입·진행 기록은 실제 완료나 현재 프로세스 생존으로 승격하지 않는다', () => {
  const complete = {terminal_artifacts_finalized: true, input_post_count: 2, completed_count: 2, pending_count: 0, failed_count: 0};
  assert.match(ui.runCompletionSummary({}).label, /미기록/);
  assert.equal(ui.runCompletionSummary({terminal_artifacts_finalized: true}).state, 'UNKNOWN');
  assert.equal(ui.runCompletionSummary({...complete, failed_count: null}).state, 'UNKNOWN');
  assert.equal(ui.runCompletionSummary({...complete, terminal_artifacts_finalized: null}).state, 'UNKNOWN');
  for (const value of [true, false, '0', -1, {}, [], 1.5, Number.MAX_SAFE_INTEGER + 1]) {
    assert.match(ui.runCompletionSummary({...complete, failed_count: value}).label, /형식 불일치/);
  }
  for (const value of ['true', 1, {}, []])
    assert.match(ui.runCompletionSummary({...complete, terminal_artifacts_finalized: value}).label, /형식 불일치/);
  const progress = {...complete, terminal_artifacts_finalized: false, completed_count: 1};
  assert.equal(ui.runCompletionSummary(progress).state, 'IN_PROGRESS_RECORDED');
  const html = ui.renderRunContext({run_manifest: {binding_status: 'PARTIAL', summary: progress}});
  assert.match(html, /현재 프로세스 생존을 확인한 값이 아닙니다/);
  assert.doesNotMatch(ui.renderRunContext({run_manifest: {binding_status: 'MISMATCH', summary: {}}}), /완료 상태<\/div><div class="value">처리 완료</);
});

test('완료 행 부분집합은 전체 완료로 표시하지 않으며 원본의 과거 subset 생성과 구분한다', () => {
  const complete = {terminal_artifacts_finalized: true, input_post_count: 1, completed_count: 1,
    pending_count: 0, failed_count: 0, completed_subset_written: true, completed_subset_count: 1};
  assert.equal(ui.runCompletionSummary(complete, 'COMPLETED_SUBSET').state, 'PARTIAL');
  assert.equal(ui.runCompletionSummary({...complete, completed_subset_only: true}, 'RESULT').state, 'PARTIAL');
  assert.equal(ui.runCompletionSummary(complete, 'RESULT').state, 'COMPLETED');
  const html = ui.renderRunContext({run_manifest: {binding_status: 'BOUND', artifact_kind: 'COMPLETED_SUBSET', summary: complete}});
  assert.match(html, /부분 결과 · 전체 실행 완료 아님/);
});

test('이력 목록은 최종 저장과 실패 기록을 분리하고 상세와 같은 상태 해석을 사용한다', () => {
  const summary = {terminal_artifacts_finalized: true, input_post_count: 2, completed_count: 2, pending_count: 0, failed_count: 1};
  const run = {run_key: 'selected', completion_status: 'FINAL', artifact_kind: 'RESULT', manifest_summary: summary};
  assert.match(ui.renderHistoryRun(run), /최종 저장 · 실패 기록 있음 · 종료 확정/);
  const detail = {run_manifest: {binding_status: 'BOUND', artifact_kind: 'RESULT', summary}};
  assert.match(ui.renderRunContext(detail), /완료 상태<\/div><div class="value">실패 기록 있음 · 종료 확정</);
  assert.match(ui.renderHistoryRun({...run, manifest_summary: {}}), /최종 저장/);
});

test('원문 완료 상태는 임의 문자열을 신뢰하지 않고 대기 값을 남은 실행 행으로 부르지 않는다', () => {
  const summary = {terminal_artifacts_finalized: false, completed_count: 2, flushed_count: 1,
    input_post_count: 3, pending_count: 1, failed_count: 0, status: '<script>DONE</script>', completion_status: 'FINAL'};
  const before = JSON.stringify(summary);
  const html = ui.renderRunContext({run_manifest: {binding_status: 'BOUND', summary}});
  assert.match(html, /진행 중으로 기록됨/);
  assert.match(html, /저장 대기 수<\/div><div class="value">1</);
  assert.match(html, /처리 후 순서대로 저장하기를 기다리는 결과 수/);
  assert.doesNotMatch(html, /<script>/);
  assert.equal(JSON.stringify(summary), before);
});

test('이력 건수는 manifest 처리 결과와 실제 파일의 저장 결과를 구별한다', () => {
  const summary = {terminal_artifacts_finalized: false, input_post_count: 3, completed_count: 2,
    flushed_count: 1, pending_count: 1, failed_count: 0};
  const run = {run_key: 'progress', completion_status: 'PARTIAL', artifact_kind: 'RESULT',
    post_count_source: 'manifest', post_count: 2, manifest_summary: summary};
  const before = JSON.stringify(run);
  const list = ui.renderHistoryRun(run);
  assert.match(list, /처리 결과 2건/);
  assert.doesNotMatch(list, /저장(?:된 결과)? 2건/);
  const detail = ui.renderRunContext({run_manifest: {binding_status: 'BOUND', artifact_kind: 'RESULT', summary}});
  assert.match(detail, /처리 결과 수<\/div><div class="value">2</);
  assert.match(detail, /저장된 결과 수<\/div><div class="value">1</);
  assert.match(detail, /저장 대기 수<\/div><div class="value">1</);
  assert.match(ui.renderHistoryRun({...run, artifact_kind: 'COMPLETED_SUBSET'}), /완료 행 부분집합.*처리 결과 2건/);
  assert.match(ui.renderHistoryRun({run_key: 'legacy', post_count_source: 'result', post_count: 2}), /저장된 결과 2건/);
  assert.equal(JSON.stringify(run), before);
});

test('이력 건수의 출처·값 미기록과 null을 저장 0건으로 바꾸지 않는다', () => {
  for (const [source, label] of [['manifest', '처리 결과'], ['result', '저장된 결과'], ['unknown', '결과 수'], [null, '결과 수'], [undefined, '결과 수']]) {
    for (const [value, shown] of [[undefined, '미기록'], [null, 'null · 산정값 없음'], [0, '0']]) {
      const run = {run_key: 'count-only'};
      if (source !== undefined) run.post_count_source = source;
      if (value !== undefined) run.post_count = value;
      const before = JSON.stringify(run), html = ui.renderHistoryRun(run);
      assert.ok(html.includes(label + ' ' + shown + '건'), source + ':' + shown);
      if (value !== 0) assert.doesNotMatch(html, /(?:처리 결과|저장된 결과|결과 수) 0건/);
      assert.equal(JSON.stringify(run), before);
    }
  }
  assert.match(ui.renderHistoryRun({post_count: 2}), /결과 수 2건/);
});

test('행 PENDING·부분 trace와 manifest 연결32·NOT_ESTIMABLE을 따로 표시한다', () => {
  const data = {
    run_meta: {
      decision_call_attempt_receipt: { publication_link_status: 'PENDING_EXTERNAL_LEDGER_LINK' },
      decision_call_measurement: { mode: 'SHADOW', binding_status: 'UNBOUND', actual_kpi_eligible: false },
      decision_call_ledger_summary: {
        actual_kpi_status: 'PENDING_INDEPENDENT_READBACK', usage_status: 'COMPLETE_PROVIDER_REPORTED',
        derived_observation: { expert_calls: 16, prompt_tokens: 215335, completion_tokens: 11273, total_tokens: 226608 },
        actual_metrics: { expert_calls: null, total_tokens: null },
      },
      decision_cost_trace: { measurement_status: 'PARTIAL_AGGREGATE_NO_CALL_EVENTS', total_tokens: 111676 },
    },
    run_manifest: { binding_status: 'BOUND', summary: { run_id: 'r32', decision_call_ledger_summary: {
      actual_kpi_status: 'NOT_ESTIMABLE', measurement_binding_status: 'UNBOUND_PARTIAL',
      linked_row_attempt_count: 32, sealed_row_attempt_count: 32, open_call_count: 0,
      derived_observation: { total_tokens: 4328129 }, actual_metrics: { total_tokens: null },
    } } },
  };
  const before = JSON.stringify(data);
  const html = ui.renderRunContext(data);
  for (const text of ['행 저장 시점', '실행 manifest', 'PENDING_EXTERNAL_LEDGER_LINK', 'NOT_ESTIMABLE', 'UNBOUND_PARTIAL',
    '226608', '111676', '4328129', 'null · 산정값 없음', '연결 행', '>32<', '>0<']) assert.ok(html.includes(text), text);
  assert.equal(JSON.stringify(data), before);
  assert.match(ui.renderRunContext({}), /이 행에는 호출·측정 기록이 없습니다/);
});

test('유효 설정은 OFF·false·출처·실효 병렬을 보존한다', () => {
  const config = {
    schema_version: 'expert_execution_config_v1', profile: 'low-load', profile_source: 'CLI',
    settings: { vlm: { value: false, source: 'CLI' }, ocr: { value: true, source: 'ENV' },
      ledger_mode: { value: 'OFF', source: 'DEFAULT' }, context_diagnostics: { value: 'OFF', source: 'DEFAULT' } },
    requested_parallel: 1, effective_parallel: 1,
    source: { entry_point: 'C:/project/expert_main.py', entry_sha256: 'abc', runtime_source_sha256: 'def' },
    image_review: { ready: false, skip_reason_codes: ['VLM_DISABLED'] },
  };
  const html = ui.renderExecutionConfig(config);
  assert.match(html, /설정 출처/);
  assert.match(html, />false</);
  assert.match(html, />OFF</);
  assert.match(html, /1 \/ 1/);
  assert.match(html, /VLM_DISABLED/);
  assert.match(ui.executionSummary(config), /VLM false/);
  assert.match(ui.renderExecutionConfig(null), /유효 설정 기록이 없습니다/);
});

test('문맥 진단은 생산 필드와 원문 위치를 표시하고 미저장·OFF·TRUNCATED를 구분한다', () => {
  assert.match(ui.renderContextDiagnostics(undefined), /구조화 진단이 저장되지 않았습니다/);
  for (const status of ['OFF', 'NOT_AVAILABLE', 'TRUNCATED']) {
    assert.match(ui.renderContextDiagnostics({ status, publication_authority: false, reason_codes: ['LIMIT'] }), new RegExp(status));
  }
  const diagnostics = {
    status: 'STORED', publication_authority: false, max_bytes: 65536,
    projection: { speech_act: 'QUESTION', target_surface: '작품', work_roles: { primary: '후보A' } },
    channels: [{ field: 'analysis.notes', value: '<script>위험</script>', value_kind: 'SOURCE_BOUND', locations: [{ raw_path: 'comments[5]', raw_text_span: [0, 9] }] }],
    explanation: { supported: true, proofs: [{ claimant: '검미성', claim_kind: 'THIRD_PERSON', raw_path: 'comments[5]', sourcequote: '검미성이...' }] },
    ledgers: [{ source_id: 'comment:5', source_role: 'comment',
      evaluations: [{ event_id: 'e5', speaker: '댓글 화자', actor: '검미성', grammatical_subject: { text: '검미성이', explicit: true },
        objects: [{ text: 'ts녀', relation: 'OBJECT' }], evidence_text: '검미성이 ts녀를 사랑해서...' }],
      graph_edges: [{ source_id: 'e5', relation: 'ABOUT', target_id: 'ts녀' }] }],
  };
  const before = JSON.stringify(diagnostics);
  const html = ui.renderContextDiagnostics(diagnostics);
  assert.match(html, /검미성/);
  assert.match(html, /comments\[5\]/);
  assert.match(html, /문법상 주어/);
  assert.match(html, /댓글 화자/);
  assert.match(html, /대상과 관계/);
  assert.match(html, /공개 권한을 부여하지 않습니다/);
  assert.doesNotMatch(html, /<script>/);
  assert.equal(JSON.stringify(diagnostics), before);
});

function historyView(fetch) {
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, { textContent: '', innerHTML: '', classList: { add() {}, remove() {} } });
    return elements.get(id);
  };
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  const start = html.indexOf('async function loadHistoryDetail(');
  const end = html.indexOf('// ─── Helpers', start);
  const context = vm.createContext({
    document: { getElementById: get }, fetch, DashboardPresentation: ui, encodeURIComponent,
    historySelectionVersion: 0, historyModalVersion: 0, historyFileName: '', historyLogFileName: '',
    historyCurrentPage: 0, historyPageData: [], historyTotalResults: 0, historyRunItems: new Map(),
    HISTORY_PAGE_SIZE: 50, renderHistoryResults() {}, updateHistoryPager() {}, tailLogLinesForRender: x => x,
  });
  vm.runInContext(html.slice(start, end), context);
  return { context, get };
}

test('중첩 이력 선택은 opaque key를 인코딩하고 로그도 같은 key로 조회한다', async () => {
  const paths = [];
  const view = historyView(async url => {
    paths.push(url);
    return { ok: true, json: async () => url.includes('/log?')
      ? { lines: ['해당 실행 로그'], source: 'bound' }
      : { items: [{ post_id: 7 }], total: 1, stats: { relevant: 1, identified: 0, noise: 0 },
        run: { run_key: 'opaque key', filename: 'result.json', relative_path: 'nested/result.json', completion_status: 'FINAL' },
        run_manifest: { binding_status: 'BOUND', summary: {} } } };
  });
  await vm.runInContext("loadHistoryDetail('opaque key', 'unrelated.log')", view.context);
  assert.equal(paths[0], '/api/runs/opaque%20key?summary=1&offset=0&limit=50');
  assert.equal(paths[1], '/api/runs/opaque%20key/log?tail=500');
  assert.equal(view.get('history-detail-title').textContent, 'nested/result.json');
  assert.match(view.get('history-run-summary').textContent, /최종 저장.*UNKNOWN/);
  assert.match(view.get('history-log-area').innerHTML, /해당 실행 로그/);
});

test('늦게 도착한 이전 실행 응답이 새 실행이나 닫힌 이력을 덮어쓰지 않는다', async () => {
  let resolveOld;
  const old = new Promise(resolve => { resolveOld = resolve; });
  const response = id => ({ ok: true, json: async () => ({ items: [{ post_id: id }], total: 1, run: { filename: 'run' + id }, stats: {} }) });
  const view = historyView(url => url.includes('/old?') ? old
    : Promise.resolve(url.includes('/log?') ? { ok: false, json: async () => ({ error: 'missing' }) } : response(2)));
  const pending = vm.runInContext("loadHistoryDetail('old', '')", view.context);
  await vm.runInContext("loadHistoryDetail('new', '')", view.context);
  resolveOld(response(1));
  await pending;
  assert.equal(view.context.historyPageData[0].post_id, 2);
  assert.equal(view.get('history-detail-title').textContent, 'run2');
  vm.runInContext('closeHistoryDetail()', view.context);
  assert.equal(view.context.historyFileName, '');
});

test('실제 상세 모달은 live와 history 모두 메모·NSFW·실행 기록을 표시한다', () => {
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, { innerHTML: '', textContent: '', style: {} });
    return elements.get(id);
  };
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  const start = html.indexOf('function showModal(d, mode)');
  const end = html.indexOf('function closeModal()', start);
  const context = vm.createContext({
    document: { getElementById: get, body: { style: {} } }, DashboardPresentation: ui,
    historyFileName: 'opaque-run', modalHistoryRunKey: '', _modalCurrentData: null, _updateModalNavButtons() {},
    escHtml: value => ui.safeLink('', String(value ?? '')), dkv: (label, value) => '<div>' + label + ': ' + value + '</div>',
    TOPICALITY_LABELS: {core_relevant: '핵심 관련', adjacent_relevant: '주변 관련', unrelated: '무관'},
    pickDisplayWorkTitle: () => '미확정',
    enumLabel: value => value || '미기록', confBadge: () => '', fmtNum: value => String(value),
    SUBTYPE_LABELS: {}, WORK_RESOLUTION_LABELS: {}, ANCHOR_TYPE_LABELS: {}, ANCHOR_STRENGTH_LABELS: {},
  });
  vm.runInContext(html.slice(html.indexOf('function topicalityMeta('), html.indexOf('function compactStructureText(')), context);
  vm.runInContext(html.slice(start, end), context);
  vm.runInContext(html.slice(html.indexOf('function mergeLiveDetail('), html.indexOf('function titleLabel(')), context);
  const identity = { reason: '원문 판정', is_relevant: true };
  const analysis = { notes: '별도 분석 메모', is_nsfw: false };
  const base = { post_id: 42, title: '제목', recovery_execution: recoveryViewFixture(), run_meta: {
    execution_config: { profile: 'low-load', settings: {}, requested_parallel: 1, effective_parallel: 1 },
    candidate_retrieval_shadow: {mode: 'SHADOW', status: 'NOT_AVAILABLE', post_id: 42,
      publication_authority: false, ranked_candidates: [], reason_codes: ['PIPELINE_NOT_EXECUTED']},
    candidate_calibration_shadow: {schema_version: 'candidate_calibration_shadow_v1', mode: 'SHADOW',
      status: 'NOT_EXECUTED', reason_codes: ['CALIBRATION_NOT_EXECUTED'], calibration_shadow: null},
    candidate_reranker_capture: {schema_version: 'candidate_reranker_capture_ref_v1', mode: 'SHADOW',
      status: 'SAVED', capture_sha256: 'modal-capture-fixed', artifact: {path: 'capture/display-only.json', bytes: 7}},
    candidate_reranker_semantics: semanticsViewFixture(),
    candidate_reranker_semantics_capture: {schema_version: 'candidate_reranker_semantics_capture_ref_v1',
      status: 'SAVED', observation_sha256: 'modal-semantics-fixed', artifact: {path: 'semantics/display-only.json', bytes: 9}},
    community_knowledge_readback: {mode: 'READ_ONLY', status: 'AMBIGUOUS', post_id: 42,
      public_authority: false, central_db_write: false, candidates: [], consumption: {status: 'PROMPT_SECTION_INCLUDED'}},
  } };
  context.liveDetail = { ...base, ...identity, analysis };
  // live는 요약+상세 병합, history는 원본 상세 payload를 공통 모달에 전달한다.
  vm.runInContext('live = mergeLiveDetail({post_id: 42, recovery_execution: {binding_status: "MISSING"}}, liveDetail)', context);
  context.history = { ...base, analysis_result: { identity, analysis } };
  for (const mode of ['live', 'history']) {
    vm.runInContext("showModal(" + mode + ", '" + mode + "')", context);
    const body = get('modal-body').innerHTML;
    for (const text of ['원문 판정', '별도 분석 메모', 'false · NSFW 해당 없음', 'low-load', '구조화 진단이 저장되지 않았습니다', '작품 후보 회수 · SHADOW', 'PIPELINE_NOT_EXECUTED', '커뮤니티 지식 · READ_ONLY', 'PROMPT_SECTION_INCLUDED', '선택 행 · R6 로컬 복구 확인 결과', '파일·base 연결 확인', 'report-fingerprint']) {
      assert.ok(body.includes(text), mode + ': ' + text);
    }
    for (const text of ['후보 확률 교정 · FROZEN SHADOW', 'CALIBRATION_NOT_EXECUTED',
      '선택 전 원문 capture · 저장 참조', 'modal-capture-fixed', 'capture/display-only.json',
      '선택 전 의미 역할 · 별도 SHADOW', 'ROLE_POLICY_TRAINING_BINDING_PENDING', '점수·교정 입력 미사용',
      '의미 역할 capture · 저장 참조', 'modal-semantics-fixed', 'semantics/display-only.json']) {
      assert.ok(body.includes(text), mode + ': ' + text);
    }
  }
  // 제목이 두 줄을 넘어 잘려도 마우스를 올리면 전체를 읽을 수 있다.
  assert.equal(get('modal-title').title, '#42 — 제목');
  assert.match(get('modal-body').innerHTML, /openHistoryRunLog/);
  assert.doesNotMatch(get('modal-body').innerHTML, /onclick="openPostLog/);
  assert.equal(context.modalHistoryRunKey, 'opaque-run');
  // 생산자가 저장한 optional 상태만 공통 NSFW 표시기에 전달한다.
  // live 상세의 새 analysis가 이전 요약 상태를 대체하며 history와 같은 문구를 낸다.
  const assessmentCases = [
    [{is_nsfw: false, nsfw_assessment_status: 'NOT_EVALUATED'}, '미평가 · NSFW 여부 미확인'],
    [{is_nsfw: false, nsfw_assessment_status: 'MODEL_REPORTED'}, 'false · NSFW 해당 없음 · 모델 보고값'],
    [{is_nsfw: true, nsfw_assessment_status: 'MODEL_REPORTED'}, 'true · NSFW 해당 · 모델 보고값'],
    [{is_nsfw: true, nsfw_assessment_status: 'SOURCE_RULE_POSITIVE'}, 'true · NSFW 해당 · 규칙 양성'],
    [{is_nsfw: true, nsfw_assessment_status: 'NOT_EVALUATED'}, '상태 불일치 · NSFW 여부 미확인'],
    [{is_nsfw: false, nsfw_assessment_status: 'SOURCE_RULE_POSITIVE'}, '상태 불일치 · NSFW 여부 미확인'],
    [{is_nsfw: 'false', nsfw_assessment_status: 'MODEL_REPORTED'}, '형식 불일치 · NSFW 여부 미확인'],
    [{is_nsfw: null, nsfw_assessment_status: 'NOT_EVALUATED'}, '형식 불일치 · NSFW 여부 미확인'],
    [{nsfw_assessment_status: 'MODEL_REPORTED'}, '형식 불일치 · NSFW 여부 미확인'],
    [{is_nsfw: false, nsfw_assessment_status: '<img src=x onerror=bad()>'}, '상태 미확인 · NSFW 여부 미확인'],
    [{is_nsfw: false, nsfw_assessment_status: {message: '<script>bad()</script>'}}, '상태 미확인 · NSFW 여부 미확인'],
    [{is_nsfw: false}, 'false · NSFW 해당 없음'],
    [{is_nsfw: false, nsfw_assessment_status: null}, 'false · NSFW 해당 없음'],
    [{is_nsfw: true}, 'true · NSFW 해당'],
    [{}, '미기록 · 판정 미확인'],
  ];
  for (const [fields, expected] of assessmentCases) {
    const sampleAnalysis = {...analysis, ...fields};
    if (!Object.hasOwn(fields, 'is_nsfw')) delete sampleAnalysis.is_nsfw;
    const before = JSON.stringify(sampleAnalysis);
    context.assessmentDetail = {...base, ...identity, analysis: sampleAnalysis};
    vm.runInContext('assessmentLive = mergeLiveDetail({post_id: 42, analysis: {is_nsfw: true, nsfw_assessment_status: "SOURCE_RULE_POSITIVE"}}, assessmentDetail)', context);
    context.assessmentHistory = {...base, analysis_result: {identity, analysis: sampleAnalysis}};
    for (const mode of ['live', 'history']) {
      vm.runInContext("showModal(" + (mode === 'live' ? 'assessmentLive' : 'assessmentHistory') + ", '" + mode + "')", context);
      const body = get('modal-body').innerHTML;
      assert.ok(body.includes('<div>NSFW: ' + expected + '</div>'), mode + ': ' + expected);
      if (expected.includes('미확인')) assert.doesNotMatch(body, /<div>NSFW: [^<]*NSFW 해당/);
      assert.doesNotMatch(body, /<img|<script>|onerror=/);
    }
    assert.equal(JSON.stringify(sampleAnalysis), before);
  }
  // 같은 행의 상세 analysis만 사용한다. 이전 요약·다른 행·다른 이력의 이유를 빌리지 않는다.
  const reasonCases = [...nsfwReasonDisplayCases(),
    [false, undefined, undefined, '평가 사유 미기록'],
    [false, 'NOT_EVALUATED', null, '평가 사유 미기록'],
    [false, 'NOT_EVALUATED', '<img src=x onerror=bad()>', '평가 사유 미확인'],
    [false, 'NOT_EVALUATED', 'SOURCE_IMAGE_RULE_POSITIVE', '평가 사유와 저장 상태가 일치하지 않습니다.']];
  for (const [position, [value, status, reason, expected]] of reasonCases.entries()) {
    const postId = position % 2 ? 43 : 42;
    const sampleAnalysis = {notes: '현재 행 메모', is_nsfw: value};
    if (status !== undefined) sampleAnalysis.nsfw_assessment_status = status;
    if (reason !== undefined) sampleAnalysis.nsfw_assessment_reason = reason;
    const before = JSON.stringify(sampleAnalysis);
    context.reasonDetail = {...base, post_id: postId, title: '현재 선택 행 ' + postId, ...identity, analysis: sampleAnalysis};
    context.reasonSummary = {post_id: postId, analysis: {is_nsfw: true,
      nsfw_assessment_status: 'SOURCE_RULE_POSITIVE', nsfw_assessment_reason: 'SOURCE_TEXT_RULE_POSITIVE'}};
    vm.runInContext('reasonLive = mergeLiveDetail(reasonSummary, reasonDetail)', context);
    context.reasonHistory = {...base, post_id: postId, title: '현재 선택 행 ' + postId, analysis_result: {identity, analysis: sampleAnalysis}};
    context.historyFileName = 'reason-run-' + position;
    for (const mode of ['live', 'history']) {
      vm.runInContext("showModal(" + (mode === 'live' ? 'reasonLive' : 'reasonHistory') + ", '" + mode + "')", context);
      const body = get('modal-body').innerHTML;
      assert.ok(body.includes('<div>NSFW 평가 사유: ' + expected + '</div>'), mode + ': ' + expected);
      assert.ok(body.includes('<div>NSFW: ' + ui.nsfwLabel(value, status) + '</div>'));
      assert.equal(context._modalCurrentData.post_id, postId);
      assert.equal(context.modalHistoryRunKey, mode === 'history' ? 'reason-run-' + position : '');
      assert.doesNotMatch(body, /<img|onerror=/);
    }
    assert.equal(JSON.stringify(sampleAnalysis), before);
  }
  // analysis 자체가 없을 때도 이전 요약의 NSFW 세 필드를 빌리지 않는다.
  // 다른 행/이력을 먼저 보여 준 뒤 같은 행과 다른 행의 상세를 반복해 검산한다.
  const missingAnalyses = [['null', null], ['empty', {}], ['missing', undefined]];
  const rowTransitions = [[42, 42], [42, 43], [43, 42], [42, 43]];
  const nsfwFields = ['is_nsfw', 'nsfw_assessment_status', 'nsfw_assessment_reason'];
  for (const [transition, [previousId, postId]] of rowTransitions.entries()) {
    for (const [variant, absentAnalysis] of missingAnalyses) {
      const oldAnalysis = {notes: '기존 메모 유지', user_segment: '기존 독자 분류', is_nsfw: true,
        nsfw_assessment_status: 'SOURCE_RULE_POSITIVE', nsfw_assessment_reason: 'SOURCE_TEXT_RULE_POSITIVE'};
      context.missingSummary = {...base, post_id: previousId, analysis: oldAnalysis};
      context.previousHistory = {...base, post_id: previousId, analysis_result: {identity, analysis: oldAnalysis}};
      context.historyFileName = 'previous-reason-run-' + transition;
      vm.runInContext("showModal(previousHistory, 'history')", context);
      assert.ok(get('modal-body').innerHTML.includes('<div>NSFW 평가 사유: 원문 텍스트가 NSFW 규칙에 해당합니다.</div>'));
      context.missingDetail = {...base, ...identity, post_id: postId, title: '현재 행 ' + postId, is_relevant: false};
      context.missingHistory = {...base, post_id: postId, analysis_result: {identity}};
      if (absentAnalysis !== undefined) {
        context.missingDetail.analysis = absentAnalysis;
        context.missingHistory.analysis_result.analysis = absentAnalysis;
      }
      const before = JSON.stringify([context.missingSummary, context.missingDetail, context.missingHistory]);
      vm.runInContext('missingLive = mergeLiveDetail(missingSummary, missingDetail)', context);
      assert.equal(context.missingLive.analysis.notes, oldAnalysis.notes);
      assert.equal(context.missingLive.analysis.user_segment, oldAnalysis.user_segment);
      for (const field of nsfwFields) assert.equal(Object.hasOwn(context.missingLive.analysis, field), false);
      context.historyFileName = 'current-reason-run-' + transition + '-' + variant;
      for (const mode of ['live', 'history']) {
        vm.runInContext("showModal(" + (mode === 'live' ? 'missingLive' : 'missingHistory') + ", '" + mode + "')", context);
        const body = get('modal-body').innerHTML;
        assert.ok(body.includes('<div>NSFW: 미기록 · 판정 미확인</div>'), mode + ': ' + variant);
        assert.ok(body.includes('<div>NSFW 평가 사유: 평가 사유 미기록</div>'), mode + ': ' + variant);
        assert.doesNotMatch(body, /<div>NSFW: [^<]*NSFW 해당/);
        assert.doesNotMatch(body, /<div>NSFW 평가 사유: 원문 텍스트가/);
        assert.equal(context._modalCurrentData.post_id, postId);
        assert.equal(context.modalHistoryRunKey, mode === 'history' ? context.historyFileName : '');
      }
      assert.equal(JSON.stringify([context.missingSummary, context.missingDetail, context.missingHistory]), before);
    }
  }
  // 행 ID도 없는 부분 상세의 NSFW 값은 현재 요약 행으로 옮기지 않는다.
  context.unboundNsfwSummary = {post_id: 42, analysis: {notes: '요약 메모'}};
  context.unboundNsfwDetail = {analysis: {notes: '상세 메모', is_nsfw: true,
    nsfw_assessment_status: 'SOURCE_RULE_POSITIVE', nsfw_assessment_reason: 'SOURCE_IMAGE_RULE_POSITIVE'}};
  const unboundBefore = JSON.stringify([context.unboundNsfwSummary, context.unboundNsfwDetail]);
  vm.runInContext('unboundNsfwLive = mergeLiveDetail(unboundNsfwSummary, unboundNsfwDetail)', context);
  assert.equal(context.unboundNsfwLive.post_id, 42);
  assert.equal(context.unboundNsfwLive.analysis.notes, '상세 메모');
  for (const field of nsfwFields) assert.equal(Object.hasOwn(context.unboundNsfwLive.analysis, field), false);
  assert.equal(JSON.stringify([context.unboundNsfwSummary, context.unboundNsfwDetail]), unboundBefore);
  context.historyFileName = 'opaque-run';
  // guard 진단도 같은 상세 payload 경로를 지나 live/history 공통 모달에 표시된다.
  const scopeDiagnostics = manyGuardDiagnostics(), scopeBefore = JSON.stringify(scopeDiagnostics);
  const scopeMeta = {...base.run_meta, source_context_diagnostics: scopeDiagnostics};
  context.scopeLiveDetail = {...base, ...identity, analysis, run_meta: scopeMeta};
  vm.runInContext('scopeLive = mergeLiveDetail({post_id: 42}, scopeLiveDetail)', context);
  context.scopeHistory = {...base, run_meta: scopeMeta, analysis_result: {identity, analysis}};
  for (const mode of ['live', 'history']) {
    vm.runInContext("showModal(" + (mode === 'live' ? 'scopeLive' : 'scopeHistory') + ", '" + mode + "')", context);
    const body = get('modal-body').innerHTML;
    const { structured, raw, open } = splitStructuredRecord(body);
    assert.equal(open, false, mode);
    for (const text of ['상태 보정 guard · 저장 기록', '표면 제목 상태 검사', '질문 발화 범위 검사',
      '같은 문맥의 상태 반영 검사', 'DECODER_GENERAL_NOUN_HIGH_MISSING', 'LITERAL_TITLE_QUESTION_PROOF_BOUND',
      'CONTEXT_ONLY_SAME_NATIVE']) assert.ok(structured.includes(text), mode + ': ' + text);
    assert.match(structured, /기록된 공개 권한<\/div><div class="value">false</);
    assertRawOnlyValuesStayInRaw(structured, raw);
  }
  assert.equal(JSON.stringify(scopeDiagnostics), scopeBefore);
  // 주변 관련은 legacy is_relevant=false와 공존한다. 별도 '무관' 배지를 붙이지 않는다.
  for (const mode of ['live', 'history']) {
    for (const [topicality, relevant, expected] of [
      ['adjacent_relevant', false, '주변 관련'], ['unrelated', false, '무관'],
      ['core_relevant', true, '핵심 관련'], [undefined, false, '무관'],
      [undefined, undefined, '미확인'],
    ]) {
      const state = {topicality, is_relevant: relevant, reason: '표시 대조'};
      context.sample = mode === 'history' ? {post_id: 1, analysis_result: {identity: state}} : {post_id: 1, ...state};
      vm.runInContext("showModal(sample, '" + mode + "')", context);
      const body = get('modal-body').innerHTML;
      assert.ok(body.includes('>' + expected + '</span>'), mode + ': ' + expected);
      assert.doesNotMatch(body, /<div>관련 여부:/);
      if (topicality === 'adjacent_relevant') assert.doesNotMatch(body, />무관<\/span>/);
      if (typeof relevant === 'boolean') {
        assert.match(body, /기존 관련 플래그 \(is_relevant\)/);
        assert.ok(body.includes('>' + relevant + '</div>'));
      }
    }
  }
});

test('게시글 상세 화면은 본문과 이미지 근거를 펼치고 기술 진단·원문·벡터 문서는 접은 채 끝까지 보존한다', () => {
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, { innerHTML: '', textContent: '', style: {} });
    return elements.get(id);
  };
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  const context = vm.createContext({
    document: { getElementById: get, body: { style: {} } }, DashboardPresentation: ui,
    historyFileName: 'opaque-run', modalHistoryRunKey: '', _modalCurrentData: null, _updateModalNavButtons() {},
    escHtml: value => ui.safeLink('', String(value ?? '')), dkv: (label, value) => '<div>' + label + ': ' + value + '</div>',
    TOPICALITY_LABELS: {}, pickDisplayWorkTitle: () => '미확정',
    enumLabel: value => value || '미기록', confBadge: () => '', fmtNum: value => String(value),
    SUBTYPE_LABELS: {}, WORK_RESOLUTION_LABELS: {}, ANCHOR_TYPE_LABELS: {}, ANCHOR_STRENGTH_LABELS: {},
  });
  vm.runInContext(html.slice(html.indexOf('function topicalityMeta('), html.indexOf('function compactStructureText(')), context);
  vm.runInContext(html.slice(html.indexOf('function showModal(d, mode)'), html.indexOf('function closeModal()')), context);
  const longNotes = '메모'.repeat(700);
  const identity = {
    reason: ['[판정 요약]', ...Array.from({ length: 14 }, (_, i) => `- 근거${i}: 값${i}`)].join('\n'), is_relevant: true,
    search_evidence_catalog: [{ eid: 'E001', url: 'https://example.com/a', title: '검색 근거 제목', snippet: '검색 요약' }],
    image_evidence_catalog: [{ eid: 'IMG001', ocr_text: '이미지 글자' }],
    candidate_ledger: { status: 'HELD' }, publish_contract_trace: { stage: 'final' },
  };
  const analysis = { notes: longNotes, community_augmentation: { topic_summary: '핵심 주제', search_index_text: '색인 문서', vector_document: '서술 문서' } };
  const base = { post_id: 7, title: '제목', recovery_execution: recoveryViewFixture(),
    content: Array.from({ length: 30 }, (_, i) => `본문 ${i}줄`), comments: Array.from({ length: 20 }, (_, i) => `댓글 ${i}번`),
    run_meta: { source_context_diagnostics: scopeGuardDisplayFixture() } };
  context.samples = { live: { ...base, ...identity, analysis }, history: { ...base, analysis_result: { identity, analysis } } };
  for (const mode of ['live', 'history']) {
    vm.runInContext(`showModal(samples.${mode}, '${mode}')`, context);
    const body = get('modal-body').innerHTML;
    assert.doesNotMatch(body, /펼치기|expand-toggle-btn|max-height/, mode);
    const only = className => {
      const found = elementsByClass(body, className);
      assert.equal(found.length, 1, mode + ': ' + className + ' ' + found.length);
      return found[0];
    };
    const evidence = title => {
      const found = elementsByClass(body, 'evidence-list').filter(item => item.inner.startsWith('<summary>' + title));
      assert.equal(found.length, 1, mode + ': ' + title);
      return found[0];
    };
    // 원글·댓글과 캡처 근거는 열려 있다.
    const source = only('source-record'), images = evidence('이미지·OCR 근거 · 1건</summary>');
    assert.equal(source.open, true, mode);
    assert.equal(images.open, true, mode);
    assert.ok(images.start < source.start, mode);
    for (const text of ['<summary>원본 게시글과 댓글</summary>', '본문 0줄', '본문 29줄', '댓글 0번', '댓글 19번']) {
      assert.ok(source.inner.includes(text), mode + ': ' + text);
    }
    // 기술 진단은 닫힌 구역 하나이고, 판정 기록과 원문은 모두 그 안에 있다.
    const tech = only('tech-diagnostics');
    assert.equal(tech.open, false, mode);
    assert.ok(source.end <= tech.start, mode);
    for (const text of [longNotes, '<summary>판정 사유 원문</summary>', '<summary>분석 메모</summary>', '검색 근거 · 1건', '상세 진단 기록',
      '후보 검토 기록 · JSON', '출력 점검 기록 · JSON', '구조화 진단 원본 · JSON']) {
      assert.ok(tech.inner.includes(text), mode + ': ' + text);
      assert.equal(countOf(body, text), 1, mode + ': ' + text);
    }
    const detailed = evidence('상세 진단 기록</summary>');
    assert.equal(detailed.open, false, mode);
    assert.ok(detailed.start > tech.start && detailed.end < tech.end, mode);
    const records = elementsByClass(body, 'raw-record');
    assert.ok(records.length > 0, mode);
    for (const record of records) {
      assert.equal(record.open, false, mode + ': ' + record.inner.slice(0, 60));
      assert.ok(record.start > tech.start && record.end < tech.end, mode + ': ' + record.inner.slice(0, 60));
    }
    const documents = elementsByClass(body, 'vector-doc-details');
    assert.deepEqual(documents.map(item => item.open), [false, false], mode);
    assert.ok(documents.every(item => item.end < source.start), mode);
    // 판정 근거는 접힌 원문을 펼치지 않아도 마지막 항목까지 읽힌다.
    assert.ok(analysisCards(body).identity.includes('근거13</dt><dd>값13'), mode);
  }
});

test('대시보드의 접는 구역은 종류별 기본 상태로 시작하고 원문·JSON·장문 블록 높이를 자르지 않는다', () => {
  const read = name => fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/' + name), 'utf8');
  const html = read('index.html');
  // 실행 이력의 설정·종료 계측도 원문처럼 접어 둔다.
  const history = elementsByClass(html.slice(html.indexOf('<div id="history-detail"')), 'raw-record')
    .filter(record => record.inner.includes('id="history-run-meta"'));
  assert.equal(history.length, 1);
  assert.match(history[0].inner, /^<summary>이 실행의 설정과 종료 계측<\/summary>/);
  assert.equal(history[0].open, false);
  // evidence-list는 근거 목록과 상세 진단 기록이 함께 쓰므로 제목으로 나눠 위의 화면 검사에서 확인한다.
  const startsOpen = { 'source-record': true, 'log-stage': true,
    'raw-record': false, 'tech-diagnostics': false, 'vector-doc-details': false };
  const seen = new Set();
  for (const [tag, attributes] of [html, read('presentation.js')].flatMap(source => [...source.matchAll(/<details\b([^>]*)>/g)])) {
    const classes = attributes.match(/\sclass="([^"]*)"/)?.[1].split(/\s+/) || [];
    if (classes.includes('evidence-list')) continue;
    const kind = Object.keys(startsOpen).filter(name => classes.includes(name));
    assert.equal(kind.length, 1, '기본 상태를 정하지 않은 접는 구역: ' + tag);
    assert.equal(/\sopen(?=[\s=]|$)/.test(attributes), startsOpen[kind[0]], tag);
    seen.add(kind[0]);
  }
  assert.deepEqual([...seen].sort(), Object.keys(startsOpen).sort());
  const longBlocks = ['raw-record', 'source-record', 'evidence-list', 'detail-block', 'reason-card', 'log-record', 'analysis-card',
    'rationale-prose', 'reputation-box', 'character-note-list', 'query-chip', 'vector-doc-details', 'vector-doc-body', 'tech-diagnostics'];
  const styled = new Set();
  for (const [, selector, body] of read('dashboard.css').matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    for (const name of longBlocks) if (new RegExp('\\.' + name + '(?![\\w-])').test(selector)) {
      styled.add(name);
      assert.doesNotMatch(body, /max-height|line-clamp/, selector.trim());
    }
  }
  assert.deepEqual([...styled].sort(), [...longBlocks].sort());
});

test('저부하 paired 관측은 저장과 검증을 구분하고 행·종료 기록을 함께 표시한다', () => {
  assert.equal(ui.renderPairedExecution(null), '');
  const start = {observed_at: '2026-10-10T00:00:00Z', binding: {arm: 'BEFORE', attempt_id: '<script>bad</script>'},
    policy_sha256: 'policy-fixed', resources: {pid: 123, priority_class: 16384, affinity_mask: 2},
    health: {ok_count: 1, failure_count: 0}};
  const meta = {paired_execution_observation: {start, end: {...start, observed_at: '2026-10-10T00:01:00Z'}}};
  const html = ui.renderRunContext({run_meta: meta, run_manifest: {summary: meta}});
  for (const text of ['행 저장 시점 · 저부하 비교 기록', '실행 manifest · 저부하 비교 기록', '시작·종료 기록 저장',
    '16384', 'policy-fixed', '정책 검증 통과를 판정하지 않습니다', 'REFERENCE_COPY_COST_ONLY']) assert.ok(html.includes(text), text);
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;script&gt;/);
  assert.match(ui.renderPairedExecution({paired_execution_observation: {start}}), /기록 미완료/);
  assert.doesNotMatch(ui.renderPairedExecution({paired_execution_observation: {start}}), /시작·종료 기록 저장/);
});

test('semantic 검토·계획은 모드와 결속을 표시하고 query 허용을 실행으로 승격하지 않는다', () => {
  const binding = {attempt_run_id: 'row-run', publication_scope_id: 'scope-row', input_index: 1,
    post_id: 7, publication_decision_id: 'decision-row', public_apply: false, receipt_sha256: 'receipt-sha'};
  const meta = {semantic_review_router_receipt: {...binding, mode: 'REVIEW_ONLY', state: 'REVIEW_REQUIRED',
    trigger_codes: ['OCR_TITLE_UNRESOLVED'], unknown_reason_codes: []},
    semantic_recovery_plan_receipt: {...binding, mode: 'PLAN_ONLY', plan: {state: 'HOLD',
      blocker_codes: ['MISSING_PRIMARY'], relationship_counts: {mentioned: 1}, primary_identity_count: 0,
      query_plan: {purposes: ['VERIFY_OFFICIAL_DETAIL_ID'], query_execution_allowed: true, max_queries: 2},
      search_calls_executed: 0, network_calls_executed: 0}}};
  const before = JSON.stringify(meta);
  const html = ui.renderSemanticReview(meta);
  for (const value of ['REVIEW_ONLY', 'PLAN_ONLY', 'REVIEW_REQUIRED', 'HOLD', 'OCR_TITLE_UNRESOLVED',
    'MISSING_PRIMARY', 'row-run', 'scope-row', 'decision-row', 'receipt-sha', '>false<', '>0<',
    '계획상 query 실행 허용', '>true<', '실제 query 생성·검색·모델 실행을 뜻하지 않습니다']) {
    assert.ok(html.includes(value), value);
  }
  assert.equal(JSON.stringify(meta), before);
  const missing = ui.renderSemanticReview({});
  assert.match(missing, /의미 검토 기록 없음/);
  assert.match(missing, /복구 계획 기록 없음/);
  assert.doesNotMatch(missing, /NO_REVIEW|>false<|>0</);
  for (const state of ['NO_REVIEW', 'NOT_APPLICABLE', 'UNKNOWN']) {
    assert.ok(ui.renderSemanticReview({semantic_review_router_receipt: {state}}).includes(state));
  }
  const blocked = ui.renderSemanticReview({semantic_recovery_plan_receipt: {mode: 'PLAN_ONLY',
    public_apply: false, plan: {state: 'UNKNOWN', query_plan: {query_execution_allowed: false, max_queries: 0}}}});
  assert.match(blocked, /UNKNOWN · 계획 미확인/);
  assert.match(blocked, />false</);
  assert.match(blocked, /계획 기록의 검색 호출 수<\/div><div class="value">미기록/);
});

test('activation manifest는 READY·OFF·NO_GO·fresh 생략과 미기록을 구분한다', () => {
  for (const [status, expected] of [['READY', '제안 기록 준비'], ['DISABLED', '비활성'],
    ['NO_GO', '제안 기록 불가·오류 확인'], ['SKIPPED_FRESH_MEASUREMENT', 'fresh 측정으로 감사 기록 생략']]) {
    const run = {recovery_activation_requested_mode: 'AUDIT_ONLY',
      recovery_activation_mode: status === 'DISABLED' ? 'OFF' : 'AUDIT_ONLY',
      recovery_activation_status: status, recovery_activation_public_apply: false,
      recovery_activation_event_count: 0, recovery_activation_append_errors: 0};
    const before = JSON.stringify(run), html = ui.renderRecoveryActivation(run);
    for (const value of [status, expected, 'AUDIT_ONLY', '>false<', '>0<', '실제 복구 실행 권한이 아닙니다']) {
      assert.ok(html.includes(value), value);
    }
    assert.equal(JSON.stringify(run), before);
    assert.doesNotMatch(html, /R6 전체 완료|복구 실행 완료|실제 provider 호출 수<\/div>/);
  }
  assert.match(ui.renderRecoveryActivation({}), /감사 기록 미기록/);
  const unknown = ui.renderRecoveryActivation({recovery_activation_mode: 'AUDIT_ONLY'});
  assert.match(unknown, /감사 기록 상태<\/div><div class="value">미기록/);
  assert.doesNotMatch(unknown, />0<|>false</);
});

test('공통 live·history 복구 표시는 행과 manifest 출처를 유지하며 저장 문자열을 escape한다', () => {
  const data = {run_meta: {semantic_review_router_receipt: {mode: 'REVIEW_ONLY', state: 'REVIEW_REQUIRED',
    attempt_run_id: 'row-attempt', trigger_codes: ['<script>bad()</script>'], public_apply: false}},
    run_manifest: {binding_status: 'BOUND', summary: {run_id: 'manifest-run',
      recovery_activation_mode: 'AUDIT_ONLY', recovery_activation_status: 'NO_GO',
      recovery_activation_error_samples: ['<img src=x onerror=bad()>']}}};
  const before = JSON.stringify(data), html = ui.renderRunContext(data);
  for (const value of ['행 저장 시점 · 의미 검토', '실행 manifest · 복구 제안 감사 기록',
    'row-attempt', 'manifest-run', 'REVIEW_ONLY', 'NO_GO', '&lt;script&gt;', '&lt;img']) assert.ok(html.includes(value), value);
  assert.doesNotMatch(html, /<script>|<img /);
  assert.equal(JSON.stringify(data), before);
});

test('R6 판독은 파일 결속과 저장자의 검증을 구분하고 합성·미산정·전체 분모를 보존한다', () => {
  const view = recoveryViewFixture(), before = JSON.stringify(view);
  const html = ui.renderRunContext({recovery_execution: view});
  for (const text of ['BOUND · 파일·base 연결 확인', 'FILE_AND_BASE_BINDING_ONLY', '보고서에 기록된 검증 상태',
    'VERIFIED_LOCAL_CONTRACT', 'COMPLETED_SIMULATION · 로컬 합성 시뮬레이션 완료', 'LOCAL_SIMULATION_ONLY',
    'SYNTHETIC_CONTRACT_ONLY', 'NOT_ESTIMABLE', 'null · 산정값 없음', '실제 provider 실행은 미연결',
    '마지막 최종화 기록 저장 I/O는 예산에서 제외', '종결 후보 저장', '최종화 저장',
    'NO_PLAN_PROVIDED · 명시 계획 없음 · 실패 아님', 'base-attempt', 'plan-fingerprint', 'journal-fingerprint']) {
    assert.ok(html.includes(text), text);
  }
  assert.match(html, /실제 외부 호출 수<\/div><div class="value">0</);
  assert.match(html, /공개 적용<\/div><div class="value">false</);
  assert.match(html, /전체 입력 수<\/div><div class="value">2</);
  assert.match(html, /명시 계획 대상 수<\/div><div class="value">1</);
  assert.equal(JSON.stringify(view), before);
});

test('R6 미기록·미계획·결속 오류는 성공 보고서를 재사용하지 않으며 오류 문자열을 escape한다', () => {
  const report = recoveryViewFixture().report;
  const labels = {MISSING: '확인 기록 없음', NO_PLAN_PROVIDED: '이 행의 명시 계획 없음 · 실패 아님', INVALID: '확인 기록 연결 오류'};
  for (const [binding_status, label] of Object.entries(labels)) {
    const html = ui.renderRecoveryExecution({binding_status, verification_scope: 'FILE_AND_BASE_BINDING_ONLY',
      reason_codes: ['<img src=x onerror=bad()>'], report});
    assert.ok(html.includes(label), binding_status);
    assert.match(html, /&lt;img/);
    assert.doesNotMatch(html, /<img |COMPLETED_SIMULATION|VERIFIED_LOCAL_CONTRACT|report-fingerprint/);
  }
  const absent = ui.renderRecoveryExecution(undefined);
  assert.match(absent, /확인 기록 없음/);
  assert.doesNotMatch(absent, /NOT_STARTED|>0<|>false</);
  for (const view of [{binding_status: 'BOUND'}, {...recoveryViewFixture(), verification_scope: 'UNRECOGNIZED'},
    {...recoveryViewFixture(), report: {...report, schema_version: 'future_schema'}}]) {
    assert.match(ui.renderRecoveryExecution(view), /스키마 또는 확인 범위 미확인/);
    assert.doesNotMatch(ui.renderRecoveryExecution(view), /COMPLETED_SIMULATION|VERIFIED_LOCAL_CONTRACT/);
  }
});

test('R6 종결 후보만 있는 시도는 최종화 미완료와 후보 출력을 따로 표시한다', () => {
  const view = recoveryViewFixture(), report = view.report;
  report.execution_status = 'INCOMPLETE'; report.pending_finalization_count = 1;
  const attempt = report.attempts[0];
  attempt.status = 'INCOMPLETE'; attempt.finalization_recorded = false; attempt.output = null;
  attempt.reason_codes = ['ATTEMPT_NOT_FINALIZED']; report.input_rows[0].state = 'INCOMPLETE';
  const html = ui.renderRecoveryExecution(view);
  assert.match(html, /저장된 실행 상태<\/div><div class="value">INCOMPLETE · 미완료</);
  assert.match(html, /종결 후보 상태<\/div><div class="value">COMPLETED_SIMULATION/);
  assert.match(html, /최종화 저장<\/div><div class="value">false</);
  assert.match(html, /최종 출력 참조<\/div><div class="value">null · 산정값 없음/);
  assert.match(html, /ATTEMPT_NOT_FINALIZED/);
  assert.match(html, /최종화 대기 수<\/div><div class="value">1</);
});

test('R6 저장 상태와 알 수 없는 값은 바꾸지 않고 원문·참조를 안전하게 표시한다', () => {
  const view = recoveryViewFixture(), report = view.report;
  for (const status of ['NOT_STARTED', 'FAILED', 'BUDGET_EXHAUSTED', 'CANCELLED', 'UNKNOWN_FUTURE']) {
    report.execution_status = status;
    const html = ui.renderRecoveryExecution(view);
    assert.ok(html.includes('저장된 실행 상태</div><div class="value">' + status), status);
  }
  report.base.post_id = '<script>bad()</script>';
  report.attempts[0].candidate_output = {path: '<img src=x onerror=bad()>'};
  report.actual_external_call_count = undefined; report.tokens = undefined;
  report.budget_observation_scope = undefined; report.finalization_persistence_in_budget = undefined;
  const html = ui.renderRecoveryExecution(view);
  assert.match(html, /&lt;script&gt;/); assert.match(html, /&lt;img/);
  assert.doesNotMatch(html, /<script>|<img |마지막 최종화 기록 저장 I\/O는 예산에서 제외/);
  assert.match(html, /실제 외부 호출 수<\/div><div class="value">미기록</);
  assert.match(html, /토큰<\/div><div class="value">미기록</);
});

test('이력 로그는 post ID 캐시와 현재 실행 로그를 사용하지 않는다', async () => {
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  const start = html.indexOf('function setLogExport(');
  const end = html.indexOf('function renderLogLines()', start);
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, { innerHTML: '', textContent: '', value: '', style: {}, dataset: {},
      querySelector: () => get(id + '-option') });
    return elements.get(id);
  };
  const paths = [];
  const context = vm.createContext({
    document: { getElementById: get, body: { style: {} }, querySelectorAll: () => [] },
    clearTimeout() {}, _logSearchTimer: null, _logRequestId: 0, _logRawLines: [],
    _logParsedSource: null, _logRecords: [], _logFilter: 'all', _logPage: 0, encodeURIComponent, _logExport: null,
    lastKnownStatus: { run_id: 'current' }, DashboardPresentation: ui,
    _cacheGetPostLog() { throw new Error('history must not read post cache'); },
    _cacheSavePostLog() { throw new Error('history must not write post cache'); },
    renderLogLines() {}, escHtml: value => String(value),
    fetch: async url => { paths.push(url); return { ok: true, headers: { get: () => 'application/json' },
      json: async () => ({ lines: ['선택 실행 원문 로그'], source: 'bound-run', run_id: 'past-run' }) }; },
  });
  vm.runInContext(html.slice(start, end), context);
  await vm.runInContext("openPostLog(42, false, 'run opaque')", context);
  assert.deepEqual(paths, ['/api/runs/run%20opaque/log?tail=500']);
  assert.equal(context._logRawLines[0], '선택 실행 원문 로그');
  assert.equal(context._logExport.scope, 'run_tail');
  assert.equal(context._logExport.post_id, null);
  assert.equal(context._logExport.run_id, 'past-run');
  assert.equal(get('log-json-copy').disabled, false);
  assert.match(get('log-modal-title').textContent, /선택 실행 로그/);
});

// 실제 로그 창 코드를 실행하고, 요청마다 응답 시점을 테스트가 정한다.
function postLogView(cache = {}) {
  const elements = new Map(), requests = [], saved = [];
  const get = id => {
    if (!elements.has(id)) elements.set(id, { innerHTML: '', textContent: '', value: '', style: {}, dataset: {},
      querySelector: () => get(id + '-option') });
    return elements.get(id);
  };
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  const context = vm.createContext({
    document: { getElementById: get, body: { style: {} }, querySelectorAll: () => [] }, DashboardPresentation: ui,
    clearTimeout() {}, _logSearchTimer: null, _logRequestId: 0, _logRawLines: [], _logParsedSource: null, _logRecords: [],
    _logFilter: 'all', _logPage: 0, _logExport: null, LOG_PAGE_SIZE: 200, encodeURIComponent, lastKnownStatus: { run_id: 'live' },
    _cacheGetPostLog: id => cache[id] || null, _cacheSavePostLog: (id, payload) => saved.push([id, payload.source, payload.line_count]),
    escHtml: value => String(value),
    fetch: url => new Promise((resolve, reject) => requests.push({ url, reject,
      reply: (status, body) => resolve({ ok: status < 400, status, headers: { get: () => 'application/json' }, json: async () => body, text: async () => '' }) })),
  });
  vm.runInContext(html.slice(html.indexOf('function setLogExport('), html.indexOf('function dkv(')), context);
  const settle = () => new Promise(resolve => setImmediate(resolve));
  // sourceEl은 textContent와 innerHTML 중 마지막에 쓴 값이 화면에 남는다.
  const source = get('log-modal-source');
  let notice = '';
  for (const key of ['textContent', 'innerHTML']) Object.defineProperty(source, key, { get: () => notice, set: value => { notice = value; } });
  return { context, get, requests, saved, settle, notice: () => notice, body: () => get('log-modal-body').innerHTML,
    open: async (id, ...args) => { context.openPostLog(id, ...args); await settle(); },
    reply: async (index, status, body) => { requests[index].reply(status, body); await settle(); } };
}
const memoryLog = id => ({ post_id: id, source: 'memory', lines: [`[W0] ${id} 메모리 하나`, `[llm-usage] ${id} 메모리 둘`] });
const fileLog = (id, count = 5) => ({ post_id: id, source: 'expert_run_20261224_180524_454217_W0.log',
  lines: Array.from({ length: count }, (_, i) => `[llm-usage] ${id} 파일 ${i}`) });

test('메모리 로그를 먼저 보인 뒤 더 긴 파일 로그로 교체하고 검색어와 필터를 유지한다', async () => {
  const view = postLogView();
  await view.open(7);
  await view.reply(0, 200, memoryLog(7));
  assert.deepEqual(view.requests.map(request => request.url), ['/api/post_log/7', '/api/post_log/7?source=file']);
  assert.match(view.body(), /7 메모리 하나/);
  assert.match(view.notice(), /메모리 로그 2줄 · 일부 구간 · 로그 파일 확인 중/);
  view.context._logFilter = 'llm';
  view.get('log-search').value = '파일 3';
  await view.reply(1, 200, fileLog(7));
  assert.equal(view.context._logRawLines.length, 5);
  assert.equal(view.context._logExport.source, 'expert_run_20261224_180524_454217_W0.log');
  assert.equal(view.context._logExport.run_id, '20261224_180524_454217');
  assert.match(view.notice(), /파일 로그 · expert_run_20261224_180524_454217_W0\.log/);
  assert.equal(view.context._logFilter, 'llm');
  assert.equal(view.get('log-search').value, '파일 3');
  assert.equal(view.get('log-modal-count').textContent, '1 / 5줄');
  assert.deepEqual(view.saved.at(-1), [7, 'expert_run_20261224_180524_454217_W0.log', 5]);
  // 파일 로그가 더 길지 않으면 보던 줄을 바꾸지 않는다.
  const same = postLogView();
  await same.open(7);
  await same.reply(0, 200, memoryLog(7));
  await same.reply(1, 200, fileLog(7, 2));
  assert.match(same.body(), /7 메모리 하나/);
  assert.match(same.notice(), /로그 파일\(2줄\)에 추가 기록 없음/);
});

test('파일 로그 조회가 실패하면 보던 줄을 유지하고 실제 상태와 다시 확인을 보인다', async () => {
  for (const [status, expected] of [[404, 'HTTP 404'], [500, 'HTTP 500'], [0, '서버 연결 실패']]) {
    const view = postLogView({ 7: memoryLog(7) });
    await view.open(7);
    await view.reply(0, 200, memoryLog(7));
    view.context._logFilter = 'llm';
    view.get('log-search').value = '둘';
    vm.runInContext('renderLogLines()', view.context);
    const shown = view.body();
    if (status) await view.reply(1, status, { post_id: 7, source: null, lines: [] });
    else { view.requests[1].reject(new TypeError('Failed to fetch')); await view.settle(); }
    assert.equal(view.body(), shown);
    assert.ok(view.notice().includes(`메모리 로그 2줄 · 일부 구간 · 로그 파일 조회 실패 (${expected})`), view.notice());
    assert.match(view.notice(), /onclick="openPostLog\(7, true\)">다시 확인<\/button>/);
    assert.doesNotMatch(view.notice(), /캐시/);
    // 다시 확인은 파일만 조회하며 결과가 올 때까지 화면·검색어·필터를 그대로 둔다.
    await view.open(7, true);
    assert.equal(view.requests.at(-1).url, '/api/post_log/7?source=file');
    assert.equal(view.requests.length, 3);
    assert.equal(view.body(), shown);
    assert.equal(view.get('log-search').value, '둘');
    await view.reply(2, 200, fileLog(7));
    assert.equal(view.context._logRawLines.length, 5);
    assert.equal(view.context._logFilter, 'llm');
  }
  // 서버에 로그가 전혀 없을 때만 브라우저 캐시를 쓰고 그 이유를 함께 적는다.
  const cached = postLogView({ 7: memoryLog(7) });
  await cached.open(7);
  await cached.reply(0, 404, { post_id: 7, source: null, lines: [] });
  assert.equal(cached.notice(), '(캐시: memory) · 서버 로그 조회 실패 · HTTP 404');
  assert.equal(cached.requests.length, 1);
});

test('늦게 도착한 이전 게시글의 파일 로그는 새 게시글이나 닫은 창에 반영하지 않는다', async () => {
  for (const status of [200, 404]) {
    const view = postLogView();
    await view.open(7);
    await view.reply(0, 200, memoryLog(7));
    await view.open(8);
    await view.reply(2, 200, memoryLog(8));
    const before = [view.body(), view.notice(), view.saved.length];
    await view.reply(1, status, status === 200 ? fileLog(7) : { lines: [] });
    assert.deepEqual([view.body(), view.notice(), view.saved.length], before);
    assert.equal(view.context._logExport.post_id, 8);
    await view.reply(3, 200, fileLog(8, 6));
    assert.match(view.body(), /8 파일 5/);
    assert.equal(view.context._logRawLines.length, 6);
  }
  const closed = postLogView();
  await closed.open(7);
  await closed.reply(0, 200, memoryLog(7));
  vm.runInContext('closeLogModal()', closed.context);
  await closed.reply(1, 200, fileLog(7));
  assert.equal(closed.context._logRawLines.length, 0);
  assert.equal(closed.context._logExport, null);
  assert.equal(closed.saved.length, 1);
});

test('표의 고정 열 비율은 합계 100%를 넘지 않는다', () => {
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  const groups = [...html.matchAll(/<colgroup>([\s\S]*?)<\/colgroup>/g)];
  assert.equal(groups.length, 3);
  for (const [, columns] of groups) {
    const total = [...columns.matchAll(/w-\[(\d+)%\]/g)].reduce((sum, match) => sum + Number(match[1]), 0);
    assert.ok(total > 0 && total <= 100, String(total));
  }
});

test('JSON 복사와 다운로드가 같은 로그를 쓰며 새 로그를 불러오면 이전 로그 공유를 막는다', async () => {
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  const code = html.slice(html.indexOf('function setLogExport('), html.indexOf('async function openPostLog('));
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, { querySelector: () => get(id + '-option') });
    return elements.get(id);
  };
  const lines = ['중복', '중복', '끝'];
  const payload = ui.logExportPayload({ lines, run_id: 'test/42' }, { postId: 42 });
  const link = { click() { this.clicked = true; }, remove() { this.removed = true; } };
  let file, clipboard, revoked;
  const context = vm.createContext({
    document: { getElementById: get, createElement: () => link, body: { appendChild() {} } },
    Blob, URL: { createObjectURL(blob) { file = blob; return 'blob:log'; }, revokeObjectURL(url) { revoked = url; } },
    _logExport: null, payload, setTimeout: callback => callback(),
    async copyTextToClipboard(text) { clipboard = text; return true; },
  });
  vm.runInContext(code, context);
  await vm.runInContext('setLogExport(payload); downloadLogJson(); copyLogJson()', context);
  assert.equal(link.download, 'post-42-log-test_42.json');
  assert.ok(link.clicked && link.removed);
  assert.equal(revoked, 'blob:log');
  assert.equal(file.type, 'application/json');
  assert.deepEqual(JSON.parse(await file.text()), payload);
  assert.deepEqual(JSON.parse(clipboard), payload);
  assert.match(get('log-json-status').textContent, /복사했습니다/);
  vm.runInContext('setLogExport(null)', context);
  assert.equal(get('log-json-status').textContent, '');
  assert.equal(get('log-json-copy').disabled, true);
  assert.equal(get('log-json-download').disabled, true);
  assert.equal(get('log-view-mode-option').disabled, true);
});

test('후보 회수는 SHADOW 상태·출처·행 결속을 표시하고 문자열을 escape한다', () => {
  assert.equal(ui.renderCandidateRetrieval(null), '');
  const html = ui.renderCandidateRetrieval({schema_version: 'candidate_retrieval_shadow_v1', mode: 'SHADOW',
    status: 'COMPLETE', post_id: 42, corpus_sha256: 'fixed-corpus', query_sha256: 'original-query',
    publication_authority: false, latency_ms: 0, binding: { run_id: 'run-42' },
    ranked_candidates: [{ corpus_candidate_id: 'immutable-1', title: '<script>alert(1)</script>', score: 0.5,
      work_id: 'work-1', edition_id: 'edition-1', media_type: 'WEB_NOVEL',
      source_refs: [{ source_ref: 'fixture://source' }] }]});
  for (const text of ['SHADOW', 'COMPLETE', 'fixed-corpus', 'original-query', 'immutable-1', 'fixture://source', 'run-42', 'work-1', 'edition-1', 'WEB_NOVEL']) {
    assert.ok(html.includes(text), text);
  }
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;script&gt;/);
  assert.match(ui.renderCandidateRetrieval({status: 'NOT_AVAILABLE', ranked_candidates: []}), /NIL.*뜻하지 않습니다/);
});

test('재정렬 관측은 합성 점수·미교정 확률·생성 상태·행 결속을 구분한다', () => {
  assert.equal(ui.renderCandidateReranker(null), '');
  const html = ui.renderCandidateReranker({mode: 'SHADOW', status: 'SCORED_SYNTHETIC',
    data_kind: 'SYNTHETIC_FIXTURE', training_status: 'NOT_TRAINED_SYNTHETIC_FIXTURE', actual_model_available: false,
    generation_status: 'COMPLETE', candidate_namespace: 'CORPUS_CANDIDATE', candidate_option_bridge_status: 'MISSING',
    probability_status: 'NOT_AVAILABLE_UNCALIBRATED', publication_authority: false, public_apply: false,
    model_manifest_sha256: 'model-fixed', query_sha256: 'query-fixed', generation_sha256: 'generation-fixed',
    ranked_candidates: [{candidate_id: '<script>alert(1)</script>', score: 0.75}],
    candidate_observations: [{candidate_id: 'candidate-A', role_observations: [{role: 'PREVIOUS', raw_path: '/title'}]}],
    binding: {attempt_id: 'attempt-fixed'}});
  for (const value of ['SCORED_SYNTHETIC', 'SYNTHETIC_FIXTURE', 'NOT_AVAILABLE_UNCALIBRATED',
    'model-fixed', 'query-fixed', 'generation-fixed', 'attempt-fixed', 'PREVIOUS', '/title', '0.75']) {
    assert.ok(html.includes(value), value);
  }
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;script&gt;/);
  assert.match(html, /학습 파라미터가 있어도 실제 자료의 성능 검증을 뜻하지 않습니다/);
  assert.match(ui.renderCandidateReranker({status: 'NOT_SCORED_GENERATION_TRUNCATED'}), /저장된 재정렬 점수가 없습니다/);
});

test('학습 재정렬은 모델 존재와 자료 종류·품질 검증을 함께 표시한다', () => {
  const html = ui.renderCandidateReranker({mode: 'SHADOW', status: 'SCORED_LEARNED',
    backend: 'PAIRWISE_LINEAR_V1', model_kind: 'LEARNED_LINEAR_BASELINE',
    data_kind: 'SYNTHETIC_FIXTURE', training_status: 'TRAINED_PAIRWISE_LINEAR',
    actual_model_available: true, model_quality_status: 'NOT_EVALUATED_BY_ADAPTER',
    model_sha256: 'learned-weights-sha', probability_status: 'NOT_AVAILABLE_UNCALIBRATED',
    ranked_candidates: [{candidate_id: 'new-id', score: 0}]});
  for (const value of ['SCORED_LEARNED', 'PAIRWISE_LINEAR_V1', 'SYNTHETIC_FIXTURE',
    'TRAINED_PAIRWISE_LINEAR', 'NOT_EVALUATED_BY_ADAPTER', 'learned-weights-sha', 'new-id']) {
    assert.ok(html.includes(value), value);
  }
  assert.match(html, /학습 파라미터 사용 가능/);
  assert.match(html, /교정된 확률이나 작품 없음/);
});

test('NIL 학습 점수는 파라미터 존재와 미교정 상태를 구분해 표시한다', () => {
  const html = ui.renderCandidateReranker({status: 'SCORED_LEARNED', backend: 'NIL_AUGMENTED_LINEAR_V1',
    nil_head_available: true, nil_score: -0.25, candidate_ranker_model_sha256: 'base-model-sha',
    nil_probability: null, selected_candidate_id: null,
    event_logits: [{label: '<img>', score: 0.1}, {label: '__NIL__', score: -0.25}]});
  for (const value of ['NIL 학습 파라미터 사용 가능', 'NIL 원시 점수', '-0.25', '__NIL__', 'base-model-sha']) {
    assert.ok(html.includes(value), value);
  }
  assert.match(html, /작품 없음의 확률이나 최종 판정으로 사용하지 않습니다/);
  assert.doesNotMatch(html, /<img>/);
  const unscored = ui.renderCandidateReranker({status: 'UNAVAILABLE_MODEL', backend: 'NIL_AUGMENTED_LINEAR_V1',
    nil_head_available: true, nil_score: null, event_logits: []});
  assert.match(unscored, /UNAVAILABLE_MODEL/);
  assert.match(unscored, /저장된 재정렬 점수가 없습니다/);
  assert.doesNotMatch(ui.renderCandidateReranker({backend: 'PAIRWISE_LINEAR_V1'}), /NIL 원시 점수/);
});

test('기존 scorer의 v1 제목 관측과 별도 의미 관측의 미소비를 구분한다', () => {
  for (const status of ['OBSERVED', 'NO_MATCH', 'AMBIGUOUS', 'NOT_EXECUTED', 'LIMIT_EXCEEDED']) {
    const html = ui.renderCandidateReranker({status: 'SCORED_LEARNED',
      preselection_role_producer: {status, reason_codes: ['AMBIGUOUS_TITLE'], counts: {observations: 2},
        policy_sha256: 'policy-roles-fixed', frozen_view_sha256: 'view-roles-fixed'},
      candidate_observations: [{candidate_id: '<img onerror=alert(1)>',
        role_observations: [{role: 'MENTIONED', raw_path: '/comments/0', start: 2, end: 5}]}]});
    for (const value of [status, 'AMBIGUOUS_TITLE', 'policy-roles-fixed', 'view-roles-fixed', 'MENTIONED', '/comments/0']) {
      assert.ok(html.includes(value), value);
    }
    assert.match(html, /이 scorer 입력의 v1 제목 출현 기록에는 MENTIONED만 남깁니다/);
    assert.match(html, /별도 의미 역할 기록은 이 점수·교정 입력에 반영하지 않습니다/);
    assert.doesNotMatch(html, /<img/);
  }
  assert.doesNotMatch(ui.renderCandidateReranker({status: 'SCORED_SYNTHETIC'}), /선택 전 역할 기록 상태/);
});

test('커뮤니티 지식은 조회와 실제 소비를 구분하고 후보 권한과 출처를 표시한다', () => {
  assert.equal(ui.renderCommunityKnowledge(null), '');
  const html = ui.renderCommunityKnowledge({schema_version: 'community_knowledge_readback_v1', mode: 'READ_ONLY',
    status: 'AMBIGUOUS', post_id: 42, snapshot_sha256: 'snapshot-fixed', query_sha256: 'query-fixed',
    public_authority: false, central_db_write: false, consumption: {status: 'PROMPT_SECTION_INCLUDED'},
    candidates: [{candidate_id: 'candidate-1', sense_candidate_id: 'sense-1', namespace: 'COMMUNITY_LEXICON',
      surface_raw: '아생갤', definition_text: '<script>alert(1)</script>', source_refs: [{source_ref: 'fixture://source'}],
      community_scope: ['fixture-community'], temporal_scope: {valid_from: '2026-10-01T00:00:00Z'},
      review_status: 'UNREVIEWED', work_alias_entries: [], lexicon_entries: [{term_kind: 'MEME'}]}],
    binding: {attempt_id: 'attempt-1'}});
  for (const text of ['READ_ONLY', 'AMBIGUOUS', 'PROMPT_SECTION_INCLUDED', 'snapshot-fixed', 'query-fixed', 'candidate-1', 'sense-1', 'fixture://source', 'attempt-1', 'fixture-community', '2026-10-01T00:00:00Z', 'UNREVIEWED', 'MEME']) {
    assert.ok(html.includes(text), text);
  }
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;script&gt;/);
  assert.match(html, /올바른 해석의 증거가 아니며/);
  assert.match(ui.renderCommunityKnowledge({status: 'UNAVAILABLE', candidates: []}), /NIL.*판정은 아닙니다/);
});

function calibrationViewFixture() {
  return {schema_version: 'candidate_calibration_shadow_v1', mode: 'SHADOW', status: 'CALIBRATED_SHADOW_BOUND',
    post_id: 42, dataset_post_id: 'dataset-42', dataset_example_id: 'frozen-42', data_kind: 'SYNTHETIC_FIXTURE',
    mapping_sha256: 'mapping-fixed', runtime_capture_sha256: 'capture-fixed',
    runtime_raw_receipt_sha256: 'runtime-raw-fixed', dataset_raw_receipt_sha256: 'dataset-raw-fixed',
    calibration_artifact_sha256: 'artifact-fixed', bundle_sha256: 'bundle-fixed', model_sha256: 'model-fixed',
    scorer_sha256: 'scorer-fixed', publication_authority: false, public_apply: false, central_db_write: false,
    action_applied: false, operational_effect: 'NONE_SHADOW_ONLY', receipt_sha256: 'calibration-receipt-fixed',
    binding: {run_id: 'run-fixed', publication_scope_id: 'scope-fixed', attempt_id: 'attempt-fixed', input_index: 1,
      post_id: 42, scope: 'FROZEN_REOBSERVATION_ONLY'},
    calibration_shadow: {probability_status: 'CALIBRATED_SHADOW_BOUND', action_applied: false,
      selected_label: '__NIL__', action: 'ASSERT_NIL', policy_sha256: 'policy-fixed',
      split_manifest_sha256: 'split-fixed', score_vector_sha256: 'vector-fixed', event_probabilities: [
        {label: 'candidate-A', probability_mass: 0, probability_scale: 1000000},
        {label: '__NIL__', probability_mass: 1000000, probability_scale: 1000000}]}};
}

function semanticsViewFixture() {
  const mention = {raw_path: '/title', start: 0, end: 3, byte_start: 0, byte_end: 9,
    text: '합성작', text_sha256: 'mention-fixed'};
  return {schema_version: 'candidate_reranker_semantics_runtime_v1', mode: 'SHADOW', status: 'OBSERVED',
    reason_codes: [], post_id: 42, publication_authority: false, public_apply: false, central_db_write: false,
    binding: {run_id: 'semantics-run', publication_scope_id: 'semantics-scope', input_index: 1,
      post_id: 42, attempt_id: 'semantics-attempt'}, receipt_sha256: 'runtime-semantics-fixed',
    consumption: {status: 'OBSERVED_NOT_CONSUMED', scorer_input_applied: false, calibration_input_applied: false,
      reason_codes: ['ROLE_POLICY_TRAINING_BINDING_PENDING'], scorer_input_sha256: 'old-scorer-view-fixed'},
    observation: {schema_version: 'candidate_preselection_semantics_v2', status: 'OBSERVED', reason_codes: [],
      policy_sha256: 'semantics-policy-fixed', parser_contract_sha256: 'parser-fixed',
      score_consumption_status: 'NOT_CONSUMED_MODEL_POLICY_UNBOUND', source_view_sha256: 'source-view-fixed',
      query_sha256: 'source-view-fixed', input_frozen_view_sha256: 'before-view-fixed',
      frozen_view_sha256: 'after-view-fixed', candidate_ids_sha256: 'ids-fixed', receipt_sha256: 'observation-fixed',
      alias_evidence_sha256: null, alias_validation: null, counts: {candidates: 1, primary: 1, previous: 0,
        comparison: 0, mentioned: 0, unresolved: 1, alias_observations: 0, observations: 1},
      observations: [{candidate_id: 'candidate-fixed', role: 'PRIMARY', mention_kind: 'EXACT_TITLE', mention,
        relation_cues: [{...mention, text: '후기', text_sha256: 'cue-fixed'}], related_mentions: [],
        speaker: 'AUTHOR', assertion: 'ASSERTED', rule_id: 'rule-fixed', alias_evidence_ids: []}],
      unresolved: [{candidate_ids: ['candidate-other'], mention, reason_codes: ['AUTHOR_STATE_UNRESOLVED']}]}};
}

test('의미 역할은 원문 근거와 미결합을 표시하고 scorer·교정 입력과 분리한다', () => {
  const value = semanticsViewFixture(), before = JSON.stringify(value);
  const html = ui.renderCandidateSemantics(value, {binding_status: 'BOUND'});
  for (const text of ['선택 전 의미 역할 · 별도 SHADOW', 'PRIMARY', 'PREVIOUS', 'COMPARISON', 'MENTIONED',
    '작가의 전작이며 독자의 과거 독서 이력이 아닙니다', '점수·교정 입력 미사용',
    'ROLE_POLICY_TRAINING_BINDING_PENDING', 'NOT_CONSUMED_MODEL_POLICY_UNBOUND',
    'semantics-policy-fixed', 'parser-fixed', 'source-view-fixed', 'before-view-fixed', 'after-view-fixed',
    'old-scorer-view-fixed', 'ids-fixed', 'observation-fixed', 'runtime-semantics-fixed',
    'semantics-run', 'semantics-scope', 'semantics-attempt', 'AUTHOR_STATE_UNRESOLVED',
    'candidate-fixed', '/title', 'mention-fixed', 'cue-fixed', 'AUTHOR', 'ASSERTED', 'rule-fixed']) {
    assert.ok(html.includes(text), text);
  }
  assert.match(html, /작가의 전작 · PREVIOUS<\/div><div class="value">0</);
  assert.match(html, /scorer 입력 적용<\/div><div class="value">false</);
  assert.match(html, /별칭 검증·출처 권한·자료 구분<\/div><div class="value">null · 산정값 없음</);
  assert.match(html, /기록 후 view SHA-256 · 모델 입력 아님/);
  assert.equal(JSON.stringify(value), before);
});

test('의미 관측 terminal·미기록·스키마 불일치는 성공이나 0건으로 보충하지 않는다', () => {
  for (const value of [undefined, null, [], false]) {
    assert.match(ui.renderCandidateSemantics(value), /기록이 저장되지 않았습니다/);
  }
  for (const status of ['NOT_EXECUTED', 'NOT_AVAILABLE', 'ERROR', 'LIMIT_EXCEEDED', 'INVALID_INPUT', 'FUTURE_STATUS']) {
    const value = semanticsViewFixture(); value.status = status;
    const html = ui.renderCandidateSemantics(value);
    assert.ok(html.includes(status));
    assert.match(html, /구조화 역할 표시 대상이 아닙니다/);
    assert.doesNotMatch(html, /주요 논의 대상 · PRIMARY<\/div>/);
  }
  for (const change of [v => { v.schema_version = 'future'; },
    v => { v.observation.schema_version = 'future'; }, v => { v.observation.status = 'NO_MATCH'; },
    v => { v.observation = null; }, v => { v.mode = 'OFF'; }]) {
    const value = semanticsViewFixture(); change(value);
    assert.doesNotMatch(ui.renderCandidateSemantics(value), /주요 논의 대상 · PRIMARY<\/div>/);
  }
  for (const status of ['NO_MATCH', 'AMBIGUOUS']) {
    const value = semanticsViewFixture(); value.status = value.observation.status = status;
    value.observation.counts = {primary: null}; value.observation.observations = [];
    const html = ui.renderCandidateSemantics(value);
    assert.match(html, /주요 논의 대상 · PRIMARY<\/div><div class="value">null · 산정값 없음</);
    assert.match(html, /작가의 전작 · PREVIOUS<\/div><div class="value">미기록</);
  }
});

test('소비 필드가 없거나 모순이면 미사용을 단정하지 않는다', () => {
  for (const consumption of [null, {}, {status: 'FUTURE_STATUS', scorer_input_applied: false, calibration_input_applied: false},
    {status: 'OBSERVED_NOT_CONSUMED', scorer_input_applied: true, calibration_input_applied: false},
    {status: 'OBSERVED_NOT_CONSUMED', scorer_input_applied: false, calibration_input_applied: true}]) {
    const html = ui.renderCandidateSemantics({...semanticsViewFixture(), consumption});
    assert.match(html, /점수·교정 입력 소비 계약 미확인/);
    assert.doesNotMatch(html, /점수·교정 입력 미사용 ·/);
  }
  for (const status of ['NOT_CONSUMED_OBSERVATION_FAILED', 'NOT_EXECUTED', 'NOT_AVAILABLE']) {
    const value = semanticsViewFixture(); value.status = 'NOT_EXECUTED'; value.observation = null;
    value.consumption.status = status;
    const html = ui.renderCandidateSemantics(value);
    assert.match(html, /점수·교정 입력 미사용 ·/);
    assert.ok(html.includes(status));
    assert.doesNotMatch(html, /주요 논의 대상 · PRIMARY<\/div>/);
  }
});

function semanticConsumerFixture() {
  const value = semanticsViewFixture();
  value.schema_version = 'candidate_reranker_semantics_runtime_v2';
  value.consumption = {schema_version: 'candidate_reranker_semantic_consumption_v1', status: 'SCORED',
    input_validated: true, backend_invoked: true, score_produced: true,
    scorer_input_applied: true, calibration_input_applied: false, reason_codes: []};
  for (const key of ['semantic_contract_sha256', 'semantic_policy_sha256', 'score_receipt_sha256',
    'model_sha256', 'scorer_sha256', 'semantic_input_sha256', 'semantic_observation_sha256', 'scorer_input_sha256']) {
    value.consumption[key] = 'a'.repeat(64);
  }
  return value;
}

test('의미 특징 실제 점수 소비와 별도 CAL 적용을 저장값대로 표시한다', () => {
  for (const calibration of [false, true]) {
    const value = semanticConsumerFixture(); value.consumption.calibration_input_applied = calibration;
    const before = JSON.stringify(value), html = ui.renderCandidateSemantics(value);
    assert.match(html, /의미 특징을 실제 점수 입력에 사용했습니다/);
    assert.match(html, /실제 자료 품질 수용을 뜻하지 않습니다/);
    assert.match(html, /실제 scorer 입력 SHA-256/);
    assert.match(html, /의미 특징 계약 SHA-256/);
    assert.match(html, /주요 논의 대상 · PRIMARY/);
    assert.doesNotMatch(html, /점수·교정 입력 미사용 ·/);
    assert.equal(JSON.stringify(value), before);
  }
});

test('의미 특징 호출 실패와 입력 검산만 된 상태를 점수 생성 성공과 구분한다', () => {
  const value = semanticConsumerFixture();
  value.consumption.status = 'BACKEND_FAILED'; value.consumption.score_produced = false;
  let html = ui.renderCandidateSemantics(value);
  assert.match(html, /점수 생성은 완료되지 않았습니다/);
  assert.doesNotMatch(html, /실제 점수 입력에 사용했습니다/);
  value.consumption.status = 'INPUT_BOUND_NOT_SCORED';
  value.consumption.backend_invoked = value.consumption.scorer_input_applied = false;
  html = ui.renderCandidateSemantics(value);
  assert.match(html, /점수기 호출은 실행되지 않았습니다/);
  assert.doesNotMatch(html, /실제 점수 입력에 사용했습니다/);
});

test('새 소비 기록도 필수 지문 누락과 모순이면 성공 표시를 보류한다', () => {
  for (const change of [v => delete v.consumption.semantic_contract_sha256,
    v => v.mode = 'OFF', v => v.status = 'NOT_EXECUTED',
    v => v.observation.status = 'NOT_EXECUTED', v => v.observation.schema_version = 'FUTURE',
    v => v.consumption.schema_version = 'FUTURE', v => v.consumption.backend_invoked = false,
    v => v.consumption.input_validated = false, v => v.consumption.score_produced = false,
    v => v.consumption.semantic_input_sha256 = '<script>오염</script>',
    v => {v.consumption = {status: 'NOT_AVAILABLE', scorer_input_applied: null, calibration_input_applied: null};}]) {
    const value = semanticConsumerFixture(); change(value);
    const html = ui.renderCandidateSemantics(value);
    assert.match(html, /점수·교정 입력 소비 계약 미확인/);
    assert.doesNotMatch(html, /의미 특징을 실제 점수 입력에 사용했습니다/);
    assert.doesNotMatch(html, /<script>/);
  }
});

test('별칭 근거·화자·모호성 객체를 escape하고 상세 표시 상한을 명시한다', () => {
  const value = semanticsViewFixture();
  value.observation.alias_evidence_sha256 = 'alias-fixed';
  value.observation.alias_validation = {schema_version: 'candidate_reranker_alias_evidence_v1',
    status: 'BOUND', data_kind: 'SYNTHETIC_FIXTURE', reason_codes: [{text: '<img src=x onerror=bad()>'}],
    bindings: [{candidate_id: 'candidate-0', alias: '합성별칭', evidence_grade: 'SYNTHETIC_FIXTURE_BOUND',
      review_authority: 'SYNTHETIC_FIXTURE', relation: {predicate: '뜻한다'}}], unresolved: []};
  value.observation.observations = Array.from({length: 33}, (_, i) => ({...value.observation.observations[0],
    candidate_id: 'candidate-' + i, mention_kind: 'VERIFIED_ALIAS', alias_evidence_ids: ['alias-1']}));
  value.observation.observations[0].relation_cues = [{text: '<script>bad()</script>'}];
  const html = ui.renderCandidateSemantics(value);
  for (const text of ['alias-fixed', 'VERIFIED_ALIAS', 'alias-1', 'SYNTHETIC_FIXTURE', 'SYNTHETIC_FIXTURE_BOUND',
    'review_authority', '뜻한다', '관계의 진실·검토자 신원을 이 화면에서 인증하지 않습니다',
    '갤·갤러리라는 표면만으로', '상세 카드 표시 상한 32개', 'candidate-32']) assert.ok(html.includes(text), text);
  assert.equal((html.match(/<summary>원문 역할 ·/g) || []).length, 32);
  assert.match(html, /&lt;script&gt;/); assert.match(html, /&lt;img/);
  assert.doesNotMatch(html, /<script>|<img/);
});

test('의미 capture는 저장·미실행·null을 보존하고 참조 파일을 링크로 열지 않는다', () => {
  assert.match(ui.renderCandidateSemanticsCapture(null), /capture 참조가 저장되지 않았습니다/);
  const value = {schema_version: 'candidate_reranker_semantics_capture_ref_v1', status: 'SAVED',
    observation_sha256: 'observation-fixed', capture_sha256: 'capture-fixed', input_snapshot_sha256: 'input-fixed',
    binding: {run_id: 'run-fixed', publication_scope_id: 'scope-fixed'}, publication_authority: false,
    public_apply: false, central_db_write: false, receipt_sha256: 'ref-fixed',
    artifact: {path: 'https://example.invalid/<img onerror=bad()>.json', sha256: 'file-fixed', bytes: 0}};
  const before = JSON.stringify(value), html = ui.renderCandidateSemanticsCapture(value);
  for (const text of ['SAVED', 'observation-fixed', 'capture-fixed', 'input-fixed', 'run-fixed', 'scope-fixed',
    'ref-fixed', 'file-fixed', '저장 성공은 모델 입력 적용이나 학습·정답 배정을 뜻하지 않습니다']) assert.ok(html.includes(text), text);
  assert.match(html, /파일 바이트 수<\/div><div class="value">0</);
  assert.match(html, /공개 권한<\/div><div class="value">false</);
  assert.match(html, /기록 객체 전체 SHA-256 · receipt self SHA와 별도/);
  assert.match(html, /&lt;img/); assert.doesNotMatch(html, /<img|<a\s|href=/);
  assert.equal(JSON.stringify(value), before);
  for (const status of ['NOT_EXECUTED', 'NOT_AVAILABLE', 'FUTURE_STATUS']) {
    const absent = ui.renderCandidateSemanticsCapture({status, artifact: null});
    assert.ok(absent.includes(status));
    assert.match(absent, /파일 참조<\/div><div class="value">null · 산정값 없음</);
    assert.match(absent, /파일 바이트 수<\/div><div class="value">미기록</);
  }
});

test('manifest 의미 정책은 행 관측을 대신하지 않고 stale scope 정책을 차단한다', () => {
  const policy = {schema_version: 'candidate_reranker_semantics_policy_v1', mode: 'SHADOW',
    producer_schema: 'candidate_preselection_semantics_v2', policy: {semantic_scope: 'PER_OCCURRENCE_AUTHOR_ASSERTION',
      authority: 'SOURCE_OBSERVATION_NOT_GOLD', parser_contract_sha256: 'manifest-parser-fixed'},
    score_consumption_status: 'NOT_CONSUMED_MODEL_POLICY_UNBOUND', alias_bundle_sha256: null,
    policy_sha256: 'manifest-semantics-fixed',
    publication_authority: false, public_apply: false, central_db_write: false};
  for (const binding_status of ['BOUND', 'PARTIAL']) {
    const html = ui.renderRunContext({run_manifest: {binding_status,
      summary: {candidate_reranker_semantics_policy: policy}}});
    assert.match(html, /실행 manifest · 선행 의미 역할 정책/);
    assert.match(html, /manifest-semantics-fixed/);
    assert.match(html, /행별 기록 성공이나 모델·교정 입력 소비를 뜻하지 않습니다/);
    assert.match(html, /실제 품질 평가<\/div><div class="value">미기록</);
    assert.match(html, /PER_OCCURRENCE_AUTHOR_ASSERTION/);
    assert.match(html, /manifest-parser-fixed/);
    assert.match(html, /SOURCE_OBSERVATION_NOT_GOLD/);
    assert.doesNotMatch(html, /선택 전 의미 역할 · 별도 SHADOW/);
  }
  for (const binding_status of ['MISMATCH', 'MISSING', undefined]) {
    const html = ui.renderRunContext({run_manifest: {binding_status, reason_codes: ['PUBLICATION_SCOPE_MISMATCH'],
      summary: {candidate_reranker_semantics_policy: policy}}});
    // The untrusted complete manifest stays in its existing raw-record section; the policy card must not adopt it.
    const policyStart = html.indexOf('<h3 class="detail-section-title">실행 manifest · 선행 의미 역할 정책');
    assert.ok(policyStart >= 0);
    const policyCard = html.slice(policyStart);
    assert.match(policyCard, /manifest 연결이 확인되지 않아/);
    assert.doesNotMatch(policyCard, /manifest-semantics-fixed/);
  }
  const row = ui.renderCandidateSemantics(semanticsViewFixture(), {binding_status: 'MISMATCH'});
  assert.match(row, /manifest 실행·공개 범위 연결 정보 불일치/);
  assert.match(row, /runtime-semantics-fixed/);
});

test('교정 카드는 저장된 FROZEN 확률 질량을 raw 점수·공개 판정과 구분한다', () => {
  const value = calibrationViewFixture(), before = JSON.stringify(value);
  const html = ui.renderCandidateCalibration(value);
  for (const text of ['FROZEN 재실행 전용', 'SYNTHETIC_FIXTURE', 'mapping-fixed', 'capture-fixed',
    'runtime-raw-fixed', 'dataset-raw-fixed', 'artifact-fixed', 'bundle-fixed', 'model-fixed', 'scorer-fixed',
    'calibration-receipt-fixed', 'run-fixed', 'attempt-fixed', 'scope-fixed', 'dataset-42', 'frozen-42',
    '__NIL__', 'candidate-A', '1000000', 'NONE_SHADOW_ONLY', 'policy-fixed', 'split-fixed', 'vector-fixed']) {
    assert.ok(html.includes(text), text);
  }
  assert.match(html, /확률 정수 질량<\/div><div class="value">0</);
  assert.match(html, /공개 권한<\/div><div class="value">false</);
  assert.match(html, /동작 적용<\/div><div class="value">false</);
  assert.match(html, /SHADOW 선택 label · 공개 선택 아님/);
  assert.match(html, /실제 자료의 교정 품질이나 최종 공개 판정을 뜻하지 않습니다/);
  assert.equal(JSON.stringify(value), before);
  assert.match(ui.renderCandidateReranker({backend: 'NIL_AUGMENTED_LINEAR_V1', nil_score: 0,
    probability_status: 'NOT_AVAILABLE_UNCALIBRATED', nil_probability: null}), /NIL 학습 점수도 미교정 원시 점수/);
});

test('교정 미기록·비결속·null은 확률 0으로 대체하지 않는다', () => {
  for (const value of [null, undefined, [], false]) {
    assert.match(ui.renderCandidateCalibration(value), /교정 기록이 저장되지 않았습니다/);
  }
  for (const status of ['NOT_AVAILABLE', 'NOT_EXECUTED', 'UNAVAILABLE', 'OFF', 'FUTURE_STATUS']) {
    const value = {...calibrationViewFixture(), status, calibration_shadow: null};
    const html = ui.renderCandidateCalibration(value);
    assert.ok(html.includes(status));
    assert.match(html, /저장된 교정 payload<\/div><div class="value">null · 산정값 없음</);
    assert.doesNotMatch(html, /고정 사건 label<\/div>/);
  }
  const stale = calibrationViewFixture(); stale.status = 'UNAVAILABLE';
  assert.doesNotMatch(ui.renderCandidateCalibration(stale), /고정 사건 label<\/div>/);
  const missing = calibrationViewFixture(); missing.calibration_shadow.event_probabilities = [{label: '__NIL__'}];
  assert.match(ui.renderCandidateCalibration(missing), /확률 정수 질량<\/div><div class="value">미기록</);
  assert.match(ui.renderCandidateCalibration(missing), /확률 기준값<\/div><div class="value">미기록</);
});

test('교정·capture의 객체 및 문자열은 escape하고 파일 링크를 만들지 않는다', () => {
  const value = calibrationViewFixture();
  value.reason_codes = [{message: '<script>bad()</script>'}];
  value.calibration_shadow.event_probabilities[0].label = {text: '<img src=x onerror=bad()>'};
  const capture = {status: 'SAVED', scope: 'PRE_SELECTION_PARSED_SOURCE_SNAPSHOT',
    training_readiness: 'NOT_ASSIGNED_OR_ADJUDICATED', fragment_count: 0, candidate_count: 0,
    observation_sha256: 'observation-fixed', capture_sha256: 'capture-fixed', frozen_view_sha256: 'view-fixed',
    input_snapshot_sha256: 'input-fixed', receipt_sha256: 'ref-fixed', publication_authority: false,
    public_apply: false, central_db_write: false, artifact: {path: '<img src=x onerror=bad()>', sha256: 'file-fixed', bytes: 0},
    binding: {run_id: 'run-fixed'}};
  const html = ui.renderCandidateCalibration(value) + ui.renderCandidateCapture(capture);
  assert.match(html, /&lt;script&gt;/); assert.match(html, /&lt;img/);
  assert.doesNotMatch(html, /<script>|<img|<a\s|href=/);
  for (const text of ['NOT_ASSIGNED_OR_ADJUDICATED', 'PRE_SELECTION_PARSED_SOURCE_SNAPSHOT',
    'observation-fixed', 'capture-fixed', 'view-fixed', 'input-fixed', 'ref-fixed', 'file-fixed', 'run-fixed']) {
    assert.ok(html.includes(text), text);
  }
  assert.match(html, /파일 바이트 수<\/div><div class="value">0</);
  assert.match(html, /저장 성공은 학습 분할 배정이나 정답 판정을 뜻하지 않습니다/);
  capture.artifact.path = 'https://example.invalid/capture.json';
  assert.doesNotMatch(ui.renderCandidateCapture(capture), /<a\s|href=/);
});

test('capture 미기록·미실행과 null 파일 참조를 보존한다', () => {
  assert.match(ui.renderCandidateCapture(null), /capture 참조가 저장되지 않았습니다/);
  for (const status of ['NOT_AVAILABLE', 'NOT_EXECUTED', 'UNKNOWN_FUTURE']) {
    const html = ui.renderCandidateCapture({status, artifact: null, publication_authority: false});
    assert.ok(html.includes(status));
    assert.match(html, /파일 참조<\/div><div class="value">null · 산정값 없음</);
    assert.match(html, /파일 바이트 수<\/div><div class="value">미기록</);
  }
});

test('manifest 교정 정책은 행 성공으로 승격하지 않고 저장 정책만 표시한다', () => {
  const policy = {mode: 'SHADOW', status: 'AVAILABLE', scope: 'FROZEN_REOBSERVATION_ONLY',
    data_kind: 'SYNTHETIC_FIXTURE', bundle_sha256: 'policy-bundle-fixed', calibration_artifact_sha256: 'policy-artifact-fixed',
    model_sha256: 'policy-model-fixed', scorer_sha256: 'policy-scorer-fixed', actual_quality_evaluated: false,
    publication_authority: false, public_apply: false};
  const html = ui.renderRunContext({run_manifest: {binding_status: 'BOUND', summary: {candidate_calibration_policy: policy}}});
  for (const text of ['실행 manifest · 후보 확률 교정 정책', 'FROZEN_REOBSERVATION_ONLY',
    'policy-bundle-fixed', 'policy-artifact-fixed', 'policy-model-fixed', 'policy-scorer-fixed']) {
    assert.ok(html.includes(text), text);
  }
  assert.match(html, /실제 품질 평가<\/div><div class="value">false</);
  assert.match(html, /정책 저장은 해당 행의 교정 실행이나 실제 자료 품질 평가 완료를 뜻하지 않습니다/);
  assert.doesNotMatch(ui.renderRunContext({run_manifest: {binding_status: 'MISMATCH', summary: {}}}),
    /실행 manifest · 후보 확률 교정 정책/);
});

// producer의 허용 필드·코드를 사용한 합성 표시 자료다. 실제 저장 관측이나 사람 정답이 아니다.
function scopeGuardDisplayFixture() {
  return {schema_version: 'source_context_diagnostics_v1', status: 'STORED', publication_authority: false,
    reason_codes: [], omitted_counts: {}, max_bytes: 65536, scope_state_guards: [
      {gate: 'surface_title_anchor', status: 'REJECTED', code: 'DECODER_GENERAL_NOUN_HIGH_MISSING', calls: 2,
        first_rejection: 'DECODER_GENERAL_NOUN_HIGH_MISSING', applied: false, publication_authority: false},
      {gate: 'propriety_question_scope', status: 'ELIGIBLE', code: 'LITERAL_TITLE_QUESTION_PROOF_BOUND', calls: 1,
        first_rejection: null, applied: false, publication_authority: false},
      {gate: 'propriety_callback', status: 'APPLIED', code: 'CONTEXT_ONLY_SAME_NATIVE', calls: 1,
        first_rejection: null, applied: true, publication_authority: false},
    ]};
}

// 25번째 guard와 화면에 따로 표시하지 않는 필드를 넣어 요약과 원본 JSON이 섞이면 드러나게 한다.
function manyGuardDiagnostics() {
  const value = scopeGuardDisplayFixture();
  for (let i = value.scope_state_guards.length; i < 25; i++) {
    value.scope_state_guards.push({gate: 'synthetic_' + i, status: 'REJECTED', code: 'DISPLAY_CODE_' + i});
  }
  return {...value, raw_only_marker: 'RAW_ONLY_VALUE <img src=x onerror=bad()>'};
}

function assertRawOnlyValuesStayInRaw(structured, raw) {
  assert.match(structured, /앞 24개 guard 항목만 표시/);
  assert.match(structured, /DISPLAY_CODE_23/);
  assert.doesNotMatch(structured, /DISPLAY_CODE_24|RAW_ONLY_VALUE/);
  assert.match(raw, /DISPLAY_CODE_23/);
  assert.match(raw, /DISPLAY_CODE_24/);
  assert.match(raw, /RAW_ONLY_VALUE &lt;img src=x onerror=bad\(\)&gt;/);
}

function scopeGuardStructured(value) {
  return splitStructuredRecord(ui.renderContextDiagnostics(value)).structured;
}

test('구조화 진단은 원본 JSON 경계가 정확히 하나일 때만 나누고 속성 순서와 open 유무에 영향받지 않는다', () => {
  const value = manyGuardDiagnostics(), before = JSON.stringify(value);
  const html = ui.renderContextDiagnostics(value), { structured, raw, open } = splitStructuredRecord(html);
  assert.equal(open, false);
  assertRawOnlyValuesStayInRaw(structured, raw);
  assert.equal(JSON.stringify(value), before);
  const tag = '<details class="raw-record">';
  assert.equal(countOf(html, tag), 1);
  for (const [variant, expectedOpen] of [['<details class="raw-record" open>', true], ['<details open class="raw-record mb-3">', true],
    ['<details class="raw-record" open="false">', true], ['<details data-kind="open" class="mb-3 raw-record">', false]]) {
    assert.deepEqual(splitStructuredRecord(html.replace(tag, variant)), { structured, raw, open: expectedOpen }, variant);
  }
  // 경계가 사라지거나 둘이 되면 전체를 요약으로 보지 않고 실패한다.
  assert.throws(() => splitStructuredRecord(html.replace(tag, '<details class="other">')), /경계 0개/);
  assert.throws(() => splitStructuredRecord(html + html), /경계 2개/);
  // 저장값에 같은 태그가 들어 있어도 escape되어 경계가 늘지 않는다.
  const forged = {...value, reason_codes: [tag + '<summary>구조화 진단 원본 · JSON</summary>']};
  assertRawOnlyValuesStayInRaw(splitStructuredRecord(ui.renderContextDiagnostics(forged)).structured, raw);
});

test('상태 guard 세 단계와 적용·거절 근거를 원본 JSON 밖에서 읽을 수 있다', () => {
  const value = scopeGuardDisplayFixture(), before = JSON.stringify(value);
  const html = scopeGuardStructured(value);
  for (const text of ['표면 제목 상태 검사 · surface_title_anchor', '질문 발화 범위 검사 · propriety_question_scope',
    '같은 문맥의 상태 반영 검사 · propriety_callback', '조건 거절 · REJECTED', '조건 충족 · ELIGIBLE',
    '적용 기록 · APPLIED', 'DECODER_GENERAL_NOUN_HIGH_MISSING', 'LITERAL_TITLE_QUESTION_PROOF_BOUND',
    'CONTEXT_ONLY_SAME_NATIVE']) assert.ok(html.includes(text), text);
  assert.match(html, /기록된 진입 수<\/div><div class="value">2</);
  assert.match(html, /첫 거절 코드<\/div><div class="value">DECODER_GENERAL_NOUN_HIGH_MISSING</);
  assert.match(html, /적용 기록 있음<\/div><div class="value">false</);
  assert.match(html, /적용 기록 있음<\/div><div class="value">true</);
  assert.match(html, /기록된 공개 권한<\/div><div class="value">false</);
  assert.match(html, /공개 권한을 부여하지 않습니다/);
  assert.match(html, /최종 품질 승인을 뜻하지 않습니다/);
  assert.equal(JSON.stringify(value), before);
});

test('guard의 마지막 상태와 이전 적용·첫 거절 기록은 서로 덮어쓰지 않는다', () => {
  const labels = {STARTED: '진입 기록', REJECTED: '조건 거절', ELIGIBLE: '조건 충족',
    APPLIED: '적용 기록', NOT_APPLIED: '적용되지 않음', SKIPPED: '건너뜀'};
  for (const [status, label] of Object.entries(labels)) {
    const value = scopeGuardDisplayFixture();
    value.scope_state_guards = [{...value.scope_state_guards[0], status, code: 'LATEST_CODE',
      applied: true, first_rejection: 'EARLIER_REJECTION', calls: 0}];
    const html = scopeGuardStructured(value);
    assert.ok(html.includes(label + ' · ' + status));
    assert.match(html, /마지막 사유 코드<\/div><div class="value">LATEST_CODE</);
    assert.match(html, /첫 거절 코드<\/div><div class="value">EARLIER_REJECTION</);
    assert.match(html, /기록된 진입 수<\/div><div class="value">0</);
    assert.match(html, /적용 기록 있음<\/div><div class="value">true</);
    assert.match(html, /마지막 기록 상태와 별개/);
  }
});

test('guard 미기록·빈 목록·OFF·NOT_AVAILABLE과 TRUNCATED를 적용 성공으로 바꾸지 않는다', () => {
  assert.match(ui.renderContextDiagnostics(undefined), /구조화 진단이 저장되지 않았습니다/);
  for (const status of ['OFF', 'NOT_AVAILABLE', 'TRUNCATED', 'STORED']) {
    for (const guards of [undefined, null, []]) {
      const html = scopeGuardStructured({status, publication_authority: false, scope_state_guards: guards});
      assert.ok(html.includes(status));
      assert.match(html, /저장된 guard 항목이 없습니다/);
      assert.match(html, /미기록만으로 미실행이나 적용 실패를 판단하지 않습니다/);
      assert.doesNotMatch(html, /적용 기록 · APPLIED|조건 충족 · ELIGIBLE/);
    }
  }
  // exporter는 최종 native receipt가 없어도 따로 저장한 guard를 내보낼 수 있다.
  const value = scopeGuardDisplayFixture(); value.status = 'NOT_AVAILABLE';
  value.reason_codes = ['NO_FINAL_NATIVE_RECEIPT'];
  assert.match(scopeGuardStructured(value), /DECODER_GENERAL_NOUN_HIGH_MISSING/);
  value.status = 'TRUNCATED'; value.omitted_counts = {'scope_state_guards.items': 1};
  assert.match(scopeGuardStructured(value), /scope_state_guards.items/);
});

test('guard 알 수 없는 값·잘못된 형식·null·미기록은 원래 차이를 유지한다', () => {
  const value = scopeGuardDisplayFixture();
  value.scope_state_guards = [{gate: 'future_guard', status: 'FUTURE_STATUS', first_rejection: null},
    {gate: 'constructor', status: 'toString', calls: null, applied: null, publication_authority: null}];
  const html = scopeGuardStructured(value);
  for (const text of ['future_guard', 'FUTURE_STATUS', 'constructor', 'toString']) assert.ok(html.includes(text));
  assert.match(html, /기록된 진입 수<\/div><div class="value">미기록</);
  assert.match(html, /적용 기록 있음<\/div><div class="value">null · 산정값 없음</);
  assert.match(html, /기록된 공개 권한<\/div><div class="value">미기록</);
  assert.doesNotMatch(html, /적용 기록 · APPLIED|function Object|function toString/);
  for (const guards of [{status: 'APPLIED'}, 'APPLIED', false]) {
    const bad = scopeGuardStructured({status: 'STORED', scope_state_guards: guards});
    assert.match(bad, /guard 목록 형식이 맞지 않습니다/);
    assert.doesNotMatch(bad, /적용 기록 · APPLIED/);
  }
  assert.match(scopeGuardStructured({status: 'STORED', scope_state_guards: [null, 'APPLIED', [], {}]}),
    /읽을 수 있는 guard 필드가 없는 항목/);
});

test('guard 문자열·객체를 escape하고 표시 상한과 원본 보존을 유지한다', () => {
  const value = scopeGuardDisplayFixture();
  value.scope_state_guards = [{gate: '<img src=x onerror=bad()>', status: '<script>bad()</script>',
    code: {text: '<svg onload=bad()>'}, first_rejection: 'https://example.invalid/<b>',
    calls: 0, applied: false, publication_authority: false}];
  const before = JSON.stringify(value), html = ui.renderContextDiagnostics(value);
  for (const text of ['&lt;img', '&lt;script&gt;', '&lt;svg', '&lt;b&gt;']) assert.ok(html.includes(text));
  assert.doesNotMatch(html, /<img|<script>|<svg|<a\s|href=/);
  assert.equal(JSON.stringify(value), before);
  const many = {status: 'STORED', scope_state_guards: Array.from({length: 25}, (_, i) => ({
    gate: 'synthetic_' + i, status: 'REJECTED', code: 'DISPLAY_CODE_' + i}))};
  const all = ui.renderContextDiagnostics(many), structured = scopeGuardStructured(many);
  assert.match(structured, /앞 24개 guard 항목만 표시/);
  assert.ok(structured.includes('DISPLAY_CODE_23'));
  assert.ok(!structured.includes('DISPLAY_CODE_24'));
  assert.ok(all.includes('DISPLAY_CODE_24'));
});

test('LLM 세션 표시는 생성 중 디코드 속도와 직전 호출 속도를 구분한다', () => {
  const now = 1000000;
  let session = ui.nextLlmSession(null, { phase: 'queued', tag: 'decoder' }, now);
  assert.equal(ui.llmSessionView(session, now + 3000).state, 'queued');
  session = ui.nextLlmSession(session, { phase: 'start', tag: 'decoder' }, now + 4000);
  session = ui.nextLlmSession(session, { phase: 'progress', tag: 'decoder', tokens: 300, elapsed_s: 12, ttft_s: 2 }, now + 16000);
  const live = ui.llmSessionView(session, now + 16500);
  assert.equal(live.state, 'streaming');
  assert.equal(live.tps, '30.0 tok/s');
  session = ui.nextLlmSession(session, { phase: 'end', tag: 'decoder', completion_tokens: 420, prompt_tokens: 9000, elapsed_s: 16, ttft_s: 2 }, now + 20000);
  const done = ui.llmSessionView(session, now + 21000);
  assert.equal(done.state, 'idle');
  assert.equal(done.tps, '30.0 tok/s');
  assert.match(done.detail, /입력 9,000 · 출력 420 토큰/);
  assert.equal(ui.nextLlmSession(session, { phase: 'unknown' }, now), null);
  const failed = ui.llmSessionView(ui.nextLlmSession(session, { phase: 'error', tag: 'decoder', error: 'ReadTimeout' }, now), now);
  assert.equal(failed.state, 'error');
});

test('현재 게시글의 검색과 OCR을 이전 LLM 호출과 구분한다', () => {
  const worker = { startedAt: 5000, activity: 'search', activityStartedAt: 10000 };
  const old = ui.nextLlmSession(null, { phase: 'start', tag: 'decoder' }, 2000);
  const search = ui.workerActivityView(worker, old, 21000);
  assert.equal(search.label, '검색·페이지 확인 중');
  assert.equal(search.timerLabel, '처리');
  assert.equal(search.startedAt, 10000);
  assert.equal(search.detail, '11초 경과');
  assert.equal(search.tps, '-');
  const queued = ui.nextLlmSession(null, { phase: 'queued', tag: 'decoder' }, 22000);
  assert.equal(ui.workerActivityView(worker, queued, 23000).state, 'queued');
  const end = ui.nextLlmSession(queued, { phase: 'end', tag: 'decoder' }, 24000);
  const ocr = { ...worker, activity: 'image_analysis', activityStartedAt: 25000 };
  assert.equal(ui.workerActivityView(ocr, end, 27000).label, '이미지·OCR 분석 중');
  assert.equal(ui.workerActivityView({ status: 'running' }, end, 27000).label, '단계 처리 중');
  assert.equal(ui.workerActivityView({ expert: 'search', status: 'running' }, end, 27000).label, '검색 단계 진행 중');
  const phase = ui.workerActivityView({ status: 'running', expertStartedAt: 25000 }, end, 27000);
  assert.equal(phase.timerLabel, '처리');
  assert.equal(phase.startedAt, 25000);
});

test('LLM 슬롯 대기는 시작 시각부터 증가하고 생성 진행 이벤트는 처리 시간을 초기화하지 않는다', () => {
  const queued = ui.nextLlmSession(null, { phase: 'queued', tag: 'decoder', at: 22 }, 24000);
  const waiting = ui.llmSessionView(queued, 28000);
  assert.equal(waiting.timerLabel, '대기');
  assert.equal(waiting.startedAt, 22000);
  assert.equal(waiting.detail, '6초째 대기');
  const started = ui.nextLlmSession(queued, { phase: 'start', tag: 'decoder', at: 31 }, 33000);
  const streamed = ui.nextLlmSession(started, { phase: 'progress', tag: 'decoder', elapsed_s: 5, tokens: 40, ttft_s: 2 }, 37000);
  const processing = ui.llmSessionView(streamed, 38000);
  assert.equal(processing.timerLabel, '처리');
  assert.equal(processing.startedAt, 31000);
  assert.equal(streamed.receivedAt, 37000);
});

test('스냅샷으로 현재 LLM 대기와 처리 시작 시각을 복원한다', () => {
  const queued = ui.sessionFromSnapshot({ phase: 'queued', tag: 'decoder', age_s: 5, elapsed_s: 0 }, 20000);
  assert.equal(ui.llmSessionView(queued, 20000).startedAt, 15000);
  const started = ui.sessionFromSnapshot({ phase: 'streaming', tag: 'decoder', age_s: 0, elapsed_s: 0 },
    26000, queued, { phase: 'start', tag: 'decoder', at: 25 });
  assert.equal(started.startedAt, 25000);
  const progress = ui.sessionFromSnapshot({ phase: 'streaming', tag: 'decoder', age_s: 1, elapsed_s: 4 },
    30600, started, { phase: 'progress', tag: 'another_call', at: 30 });
  assert.equal(progress.startedAt, 25000);
  const restored = ui.sessionFromSnapshot({ phase: 'streaming', tag: 'decoder', age_s: 3, elapsed_s: 12 }, 40000);
  assert.equal(restored.startedAt, 25000);
  const next = ui.sessionFromSnapshot({ phase: 'queued', tag: 'decoder', age_s: 2, elapsed_s: 0 }, 43000, restored);
  assert.equal(ui.llmSessionView(next, 43000).startedAt, 41000);
});

test('워커 단계 그래프는 시작 기록과 명시적 완료, 건너뜀 및 재호출을 구분한다', () => {
  const worker = {
    startedAt: 1000,
    expert: 'search',
    status: 'running',
    doneSteps: new Set(['gatekeeper', 'critic']),
    skippedSteps: new Set(['critic']),
    flowLog: [{ expert: 'discourse' }, { expert: 'search', recall: true }],
  };
  const idle = ui.renderWorkerFlow(worker);
  assert.match(idle, /Fast Path.*Gatekeeper.*Discourse.*Search.*Decoder.*Verifier.*Critic.*Synthesizer.*Arbiter/);
  assert.equal((idle.match(/class="worker-flow-arrow"/g) || []).length, 8);
  assert.match(idle, /data-step="gatekeeper" data-state="done"/);
  assert.match(idle, /data-step="discourse" data-state="seen"/);
  assert.match(idle, /data-step="search" data-state="recalled"/);
  assert.match(idle, /data-step="critic" data-state="skipped"/);
  assert.match(idle, /data-step="decoder" data-state="pending"/);
  assert.doesNotMatch(idle, /worker-flow-deliberation/);

  const queued = ui.renderWorkerFlow(worker, { phase: 'queued', tag: 'page_analyzer', startedAt: 2000 });
  assert.match(queued, /data-step="search" data-state="queued"/);
  const stale = ui.renderWorkerFlow(worker, { phase: 'queued', tag: 'debate_judge', startedAt: 500 });
  assert.doesNotMatch(stale, /worker-flow-deliberation/);
});

test('심의 그래프는 두 분기에서 실제 관찰한 호출을 동시에 표시한다', () => {
  const worker = {
    startedAt: 1000,
    expert: 'deliberation',
    status: 'running',
    flowCalls: new Map([
      ['arbiter', { phase: 'end' }],
      ['arbiter_jury_0', { phase: 'end' }],
      ['arbiter_jury_1', { phase: 'start' }],
      ['arbiter_jury_2', { phase: 'queued' }],
      ['debate_advocate', { phase: 'end' }],
      ['debate_skeptic', { phase: 'queued' }],
    ]),
  };
  const live = ui.renderWorkerFlow(worker);
  assert.match(live, /data-step="arbiter" data-state="done"/);
  assert.match(live, /aria-label="Jury".*data-step="jury" data-state="active".*응답 1\/3/);
  assert.match(live, /aria-label="Debate".*debate_advocate" data-state="done".*debate_skeptic" data-state="queued".*debate_judge" data-state="pending"/);
  assert.match(live, /data-step="deliberation_join" data-state="pending"/);
  const closed = ui.renderWorkerFlow({ ...worker, status: 'done' });
  assert.match(closed, /data-step="deliberation_join" data-state="done"/);

  const restored = ui.renderWorkerFlow({ ...worker, flowCalls: null }, { phase: 'streaming', tag: 'debate_judge', startedAt: 3000 });
  assert.match(restored, /debate_advocate" data-state="pending".*debate_judge" data-state="active"/);
  const withoutBranchEvidence = ui.renderWorkerFlow({ ...worker, status: 'done', flowCalls: null });
  assert.match(withoutBranchEvidence, /deliberation_split" data-state="pending".*조건부/);
  assert.match(withoutBranchEvidence, /data-step="deliberation_join" data-state="pending"/);
});

test('저장 건수는 다시 연결해도 이전 상태로 돌아가지 않는다', () => {
  const vm = require('node:vm');
  const fs = require('node:fs');
  const path = require('node:path');
  const html = fs.readFileSync(path.join(__dirname, '../src/llm_batch/monitor/static/index.html'), 'utf8');
  const node = {};
  const context = vm.createContext({ document: { getElementById: () => node } });
  vm.runInContext(`let storageProgress = null, storageRunId = null;
    ${html.slice(html.indexOf('function renderStorageProgress('), html.indexOf('// ─── Event Handlers'))}`, context);
  vm.runInContext("renderStorageProgress({run_id:'r1',at_epoch:10,flushed_count:4,pending_count:3,failed_count:0})", context);
  assert.equal(node.textContent, '파일 저장 4건 · 저장 순서 대기 3건');
  vm.runInContext("renderStorageProgress({run_id:'r2',at_epoch:20,flushed_count:1,pending_count:0,failed_count:0})", context);
  vm.runInContext("renderStorageProgress({run_id:'r1',updated_at:8,flushed_count:4,pending_count:2,failed_count:0})", context);
  assert.equal(node.textContent, '파일 저장 4건 · 저장 순서 대기 3건');
  vm.runInContext("renderStorageProgress({run_id:'r1',updated_at:10,flushed_count:7,pending_count:0,failed_count:1})", context);
  assert.equal(node.textContent, '파일 저장 7건 · 저장 순서 대기 0건 · 실패 1건');
  vm.runInContext("renderStorageProgress(null)", context);
  assert.equal(node.hidden, true);
});

test('심의 호출 이벤트를 해당 워커의 최신 게시글에 연결한다', () => {
  const vm = require('node:vm');
  const fs = require('node:fs');
  const html = fs.readFileSync(require.resolve('../src/llm_batch/monitor/static/index.html'), 'utf8');
  const start = html.indexOf('function recordWorkerFlowCall(');
  const stop = html.indexOf('function hydrateLlmSessions(', start);
  const prior = { worker_id: 16, startedAt: 10000 };
  const current = { worker_id: 16, startedAt: 30000 };
  const context = vm.createContext({ activeWorkers: new Map([[1, prior], [2, current]]) });
  const record = vm.runInContext(`${html.slice(start, stop)}\nrecordWorkerFlowCall`, context);
  assert.equal(record(16, { tag: 'arbiter', phase: 'end', at: 35 }), true);
  assert.equal(record(16, { tag: 'arbiter_jury_0', phase: 'start', at: 36 }), true);
  assert.equal(record(16, { tag: 'arbiter_jury_0', phase: 'queued', at: 34 }), false);
  assert.equal(record(16, { tag: 'debate_advocate', phase: 'start', at: 28 }), true);
  assert.equal(record(16, { tag: 'debate_skeptic', phase: 'start', at: 5 }), false);
  assert.equal(current.flowCalls.get('arbiter').phase, 'end');
  assert.equal(current.flowCalls.get('arbiter_jury_0').phase, 'start');
  assert.equal(current.flowCalls.has('debate_advocate'), false);
  assert.equal(prior.flowCalls.get('debate_advocate').phase, 'start');
});

test('끊긴 세션과 처리 속도 근사를 구분해 표시한다', () => {
  const stalled = ui.nextLlmSession(null, { phase: 'progress', tag: 'verifier', tokens: 10, elapsed_s: 3, ttft_s: 1 }, 0);
  assert.equal(ui.llmSessionView(stalled, 31000).state, 'stale');
  assert.equal(ui.throughputView(null).output, '-');
  assert.equal(ui.throughputView({ source: 'none' }).processed, '-');
  const approx = ui.throughputView({ source: 'post_complete', output_tps: 12.34, processed_tps: 2345.6 });
  assert.equal(approx.output, '12.3');
  assert.equal(approx.processed, '2,346');
  assert.match(approx.outputNote, /근사/);
  assert.equal(approx.outputCaption, '출력 tok/s · 최근 1분');
  const live = ui.throughputView({ source: 'llm_stream', output_tps: 80, processed_tps: 900, streaming: 4, queued: 2 });
  assert.equal(live.outputNote, 'LLM 생성 4 · 대기 2');
  const restored = ui.sessionFromSnapshot({ phase: 'streaming', tag: 'arbiter', tokens: 50, elapsed_s: 6, ttft_s: 1, age_s: 2 }, 10000);
  assert.equal(ui.llmSessionView(restored, 10000).tps, '10.0 tok/s');
});

test('작업자 로그 꼬리는 최근 기록만 같은 표시 규칙으로 그린다', () => {
  const lines = Array.from({ length: 60 }, (_, i) => `[12:00:${String(i).padStart(2, '0')}.000|W3] [OK] step ${i}`);
  const html = ui.renderWorkerLogTail(lines, { tailLines: 30, maxRecords: 5 });
  assert.match(html, /step 59/);
  assert.doesNotMatch(html, /step 54(?!\d)/);
  assert.match(ui.renderWorkerLogTail([]), /아직 로그가 없습니다/);
});

test('작업자 로그 복원은 SSE에서 빠진 줄과 반복 줄이 있어도 같은 줄을 두 번 넣지 않는다', () => {
  const fetched = ['[23:01:02.000|W3] decoder 단계 시작', '    "a": 1,', '  },', '    "b": 2,', '  },'];
  // SSE는 "b" 줄을 건너뛰었고, 서버 응답 뒤에 완료 줄이 새로 왔다.
  const done = '[23:01:09.000|W3] [OK] Decoder 완료 (7.0s)';
  assert.deepEqual(ui.mergeWorkerLogTail(fetched, ['  },', '  },', done]), [...fetched, done]);
  assert.deepEqual(ui.mergeWorkerLogTail(fetched, []), fetched);
  assert.deepEqual(ui.mergeWorkerLogTail([], [done]), [done]);
  assert.deepEqual(ui.mergeWorkerLogTail(['a', 'b'], ['c']), ['a', 'b', 'c']);
});
