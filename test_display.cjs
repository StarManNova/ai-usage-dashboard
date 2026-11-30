// Run with node --test test_display.cjs.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const page = fs.readFileSync(path.join(__dirname,'index.html'),'utf8');
const definitions = page.slice(page.indexOf('    function displayedLogin('),page.indexOf('    const monthlyNames'));
const context = vm.createContext({privateAccounts:{a:{login:'Private'}},snapshot:{a:{data:{login:'Live'}}},timeZone:'America/Mexico_City'});
vm.runInContext(definitions,context);

test('private login, editor override and verified login use the same display order',()=>{
  const account={id:'a',login:'Default'};
  assert.equal(context.displayedLogin(account,{}),'Private');
  assert.equal(context.displayedLogin(account,{login:'Saved'}),'Saved');
  delete context.privateAccounts.a;
  assert.equal(context.displayedLogin(account,{}),'Live');
});
test('balance-only readings preserve manual windows',()=>{
  const account={rows:[{name:'Credits'}]};
  const saved={windows:[{remaining:25,resetsAt:'2026-12-05T12:00'}]};
  assert.deepEqual(context.usageWindows(account,{rows:[],balance:'30 credits'},saved)[0].manual,saved.windows[0]);
});
test('window aliases match uniquely and model-specific ambiguous windows retain a separate manual row',()=>{
  const account={rows:[{name:'Five-hour',note:'Unconfirmed'}]};
  const manual={remaining:5};
  const windows=[{name:'5-hour',note:'A'}];
  assert.equal(context.usageWindows(account,{rows:windows},{windows:[manual]})[0].manual,manual);
  windows.push({name:'5-hour',note:'B'});
  const rows=context.usageWindows(account,{rows:windows},{windows:[manual]});
  assert.equal(rows.filter(x=>x.manual===manual).length,1);
  assert.equal(rows.find(x=>x.manual===manual).row,account.rows[0]);
});

test('reset details keep chronological order and skip expired grants',()=>{
  context.html=String;
  const grant=(type,expiry,count)=>({type,expiry,count});
  const items=[grant('Fable Only','2099-03-09T07:59:00Z',2),grant('Full','2000-01-01T00:00:00Z',1),grant('Full','2098-12-10T22:00:00Z',1)];
  const live=context.resetDetails({id:'a'},{resets:3,grants:items},{});
  assert.match(live.content,/Full.*12\/10.*16:00.*Fable Only ×2.*03\/09.*01:59/);
  assert.doesNotMatch(live.content,/01\/01/);
  assert.equal(live.source,'');
  context.privateAccounts.a={grants:{observedOn:'2026-11-24',items}};
  const observed=context.resetDetails({id:'a'},{},{});
  assert.equal(observed.content,live.content);
  assert.equal(observed.source,'');
  assert.equal(observed.recorded,true);
  assert.equal(context.resetDetails({id:'a'},{resets:0},{}).content,'0');
  assert.match(context.resetDetails({id:'a'},{resets:2,expiry:'2098-12-10T22:00:00Z'},{}).content,/2 available.*First expiry/);
});
test('short logins preserve custom labels and dates respect Mexico City midnight',()=>{
  context.privateAccounts.loginAliases={'test@example.org':'Test'};
  assert.equal(context.shortLogin('Test@example.org'),'Test');
  assert.equal(context.shortLogin('My alias'),'My alias');
  assert.equal(context.formatReset('2026-12-01T04:00:00Z').date,'11/30');
  assert.equal(context.observationDate('2026-01-03'),'01/03');
  assert.ok(context.remainingCell(0).indexOf('class="track known"') < context.remainingCell(0).indexOf('0%</span>'));
});

test('partial reset details retain the unknown credits and put no-expiry last among known credits',()=>{
  context.html=String;
  const items=[{type:'Full',expiry:null,count:1},{type:'Full',expiry:'2098-12-10T22:00:00Z',count:1}];
  assert.match(context.typedGrants(items,4),/12\/10.*No expiry.*Reset ×2.*Expiry unknown/);
});

test('combined credits list each amount and expiry in Mexico City',()=>{
  context.html=String;
  // Synthetic placeholder values, not a real account.
  const row={name:'Promotional',resetsAt:'2031-08-12T00:00:00Z',expiries:[
    {at:'2031-08-12T00:00:00Z',amount:'24.75 USD'},{at:'2031-08-15T00:00:00Z',amount:'30.00 USD'}]};
  assert.match(context.apiExpiry(row),/\$25<.*08\/11.*18:00.*\$30<.*08\/14.*18:00/);
  assert.match(context.apiExpiry({...row,expiries:[]}),/—/);
  assert.match(context.windowTime(row,{},'anthropic-api'),/—/);
  assert.match(context.windowTime({...row,resetsAt:'2031-09-01T10:30:00Z'},{},'anthropic-api'),/09\/01.*04:30/);
  assert.match(context.windowTime({name:'Monthly',resetsAt:'2031-04-06T00:00:00Z'},{}),/04\/05.*18:00/);
  assert.match(context.windowTime({name:'Weekly',resetsAt:null},{resetsAt:'2099-12-05T12:00'}),/12\/05.*12:00.*Manual entry/);
});

test('known expiries that passed after a reading are marked explicitly',()=>{
  const result=context.typedGrants([{type:'Full',count:2,expiry:'2000-01-01T00:00:00Z'}],3);
  assert.match(result,/Expiry unknown/);
  assert.match(result,/2 expired since last reading/);
});

// Objects created inside the page context have that context's prototypes.
const plain = value => JSON.parse(JSON.stringify(value));

function renderDashboard(data, privateAccounts = {}, clock = null, stored = {}) {
  const elements = {
    '#usage-snapshot': {textContent: JSON.stringify({accounts: data})},
    '#private-accounts': {textContent: JSON.stringify({timeZone:"America/Mexico_City", ...privateAccounts})},
    '#subscription-table': {},
    '#subscription-count': {},
    '#api-table': {},
    '#api-count': {},
    '#monthly-table': {},
    '#one-time-section': {},
    '#one-time-table': {},
    '#editor': {addEventListener() {}},
    '#edit-form': {addEventListener() {}},
    '#cancel': {addEventListener() {}}
  };
  const listeners = {};
  const document = {querySelector: selector => elements[selector],
    querySelectorAll: () => [], addEventListener(type, listener) { listeners[type] = listener; }};
  const script = page.split('<script>').pop().split('</script>')[0];
  const sandbox = {document,localStorage: {getItem: key => stored[key] ?? null}};
  if (clock !== null) {
    // Pin the page's clock so countdown fixtures and rendering read the same time.
    sandbox.Date = class extends Date {
      constructor(...args) { super(...(args.length ? args : [clock])); }
      static now() { return clock; }
    };
  }
  vm.runInNewContext(script,sandbox);
  // setClock moves the page's clock; elements show what a later tick drew.
  return {sandbox, elements, setClock: value => { clock = value; },
    toggleFiveHour(account) {
      const button = {dataset:{fiveHour:account}};
      listeners.click({target:{closest: selector => selector === '[data-five-hour]' ? button : null}});
    },
    get subscriptions() { return elements['#subscription-table'].innerHTML; },
    apis: elements['#api-table'].innerHTML,
    subscriptionCount: elements['#subscription-count'].textContent,
    apiCount: elements['#api-count'].textContent, monthly: elements['#monthly-table'].innerHTML,
    oneTime: elements['#one-time-table'].innerHTML, oneTimeHidden: elements['#one-time-section'].hidden
  };
}

function renderedBody(table, provider) {
  return table.match(new RegExp(`<tbody aria-label="${provider}(?=[ "])[^>]*>(.*?)</tbody>`))[1];
}

// The limit rows under a provider's account line.
function renderedRows(table, provider) {
  return [...renderedBody(table,provider).matchAll(/<tr(?! class="account")[^>]*>.*?<\/tr>/g)].map(match => match[0]);
}

function accountLine(table, provider) {
  return renderedBody(table,provider).match(/^<tr class="account">.*?<\/tr>/)[0];
}

function columns(table) {
  return [...table.matchAll(/<th scope="col">([^<]+)<\/th>/g)].map(match => match[1]);
}

function renderedCell(row, label) {
  return row.split(`<span class="cell-label">${label}</span>`)[1].split('</td>')[0];
}

test('billing dates in provider details use the dashboard calendar format',()=>{
  const data = {'openai-api': {data: {balance:'8.00 USD',rows:[
    {name:'Credit balance',note:'Next grant expires 2031-01-02',amount:'Billing reading on 2030-12-08'}
  ]}}, zai: {data: {rows:[{name:'Monthly',note:'Billed 2031-01-02',remaining:50}]}}};
  const {apis, subscriptions} = renderDashboard(data);
  assert.match(renderedRows(apis,'OpenAI')[0],/Billing reading on 12\/08</);
  assert.match(renderedRows(subscriptions,'ZAI')[0],/Billed 01\/02</);
});

test('Monthly credits and All APIs keep each limit line to the allowance, its size and estimates',()=>{
  const data = {'openai-api': {data: {balance:'109.00 USD',rows:[
    {name:'Credit balance',note:'Estimated from org spend',amount:'Billing reading'},
    {name:'Monthly',remaining:90,amount:'90 USD of 100 USD',note:'Estimated · assumes eligible spend uses monthly credit first'},
    {name:'Month to date',note:'0.01 USD spent since 01 Nov UTC · organization; no budget configured'}
  ]}}, 'elevenlabs-api': {data: {plan:'Creator',rows:[
    {name:'Monthly',remaining:99,amount:'252,504 credits remaining',note:'1,609 of 254,113 credits used · account plan, not this key'}
  ]}}};
  const records = {monthlyCredits:[{provider:'Editor',name:'AI credits',grantAmount:'800 credits',observedOn:'2026-11-24',
    note:'Usage summary · 51 used'}]};
  const {apis, monthly} = renderDashboard(data,records);
  const openai = renderedRows(apis,'OpenAI').map(row => renderedCell(row,'Usage'));
  // The limit and its details share one line.
  assert.deepEqual(openai,[
    '<span class="limit-name">Credit balance<span class="limit-detail"> – Estimated</span></span>',
    '<span class="limit-name">Monthly<span class="limit-detail"> – Estimated</span></span>',
    '<span class="limit-name">Month to date<span class="limit-detail"> – $0 spent since 01 Nov UTC</span></span>'
  ]);
  assert.equal(renderedCell(renderedRows(monthly,'ElevenLabs')[0],'Usage'),
    '<span class="limit-name">Monthly<span class="limit-detail"> – 1,609 of 254,113 credits used</span></span>');
  assert.equal(renderedCell(renderedRows(monthly,'Editor')[0],'Usage'),
    '<span class="limit-name">AI credits<span class="limit-detail"> – 800 credits/mo</span></span>');
  assert.doesNotMatch(apis+monthly,/assumes eligible|account plan|organization; no budget|Usage summary/);
  // Provider warnings stay.
  data['openai-api'].data.rows[0].note = 'Estimated from org spend · reported spend reached the reading; check Billing';
  data['elevenlabs-api'].data.rows[0].note += ' · subscription past due';
  const warned = renderDashboard(data,records);
  assert.match(renderedCell(renderedRows(warned.apis,'OpenAI')[0],'Usage'),
    /> – Estimated · <span class="warning">reported spend reached the reading; check Billing<\/span><\/span><\/span>$/);
  assert.match(renderedCell(renderedRows(warned.monthly,'ElevenLabs')[0],'Usage'),/ · <span class="warning">subscription past due<\/span><\/span><\/span>$/);
  // Figures in provider notes stay, without the text around them.
  const figures = renderDashboard({
    'openai-api': {data: {rows:[{name:'Monthly budget',remaining:0,note:'75.00 USD of 50.00 USD budget spent · organization'}]}},
    'tavily-api': {data: {rows:[{name:'This key',remaining:99.8,note:'2 of 1,000 credits used by this key'}]}},
    'x-api': {data: {balance:'14.34 USD',rows:[{name:'Credit balance',note:'6.78 USD prepaid · 7.56 USD free · developer account'}]}}
  }).apis;
  assert.match(renderedCell(renderedRows(figures,'OpenAI')[0],'Usage'),/ – \$75 of \$50 budget spent<\/span><\/span>$/);
  assert.match(renderedCell(renderedRows(figures,'Tavily')[0],'Usage'),/ – 2 of 1k credits used by this key<\/span><\/span>$/);
  assert.match(renderedCell(renderedRows(figures,'X API Social platform')[0],'Usage'),/ – \$7 prepaid · \$8 free<\/span><\/span>$/);
});

test('ChatGPT balance expiry sits beside the credit amount and leaves resets and private metadata in place',()=>{
  const data = {'chatgpt-pro': {data: {balance: '150 credits', rows: [
    {name:'Weekly',remaining:70,resetsAt:'2026-11-30T22:00:00Z'}
  ], resets: 1, expiry: '2098-12-10T22:00:00Z'}}};
  const privateAccounts = {'chatgpt-pro': {login: 'test@example.org', plan: 'Private plan', creditBalanceExpiresOn: '2026-12-31'},
    loginAliases: {'test@example.org': 'Private login'}};
  // More than a week before the weekly reset, so it keeps its date.
  const {subscriptions} = renderDashboard(data, privateAccounts, Date.parse('2026-11-01T12:00:00Z'));
  const rows = renderedRows(subscriptions,'ChatGPT');
  assert.equal(rows.length,2);
  // The plan follows the provider name on the account line, with the login after it.
  assert.equal(accountLine(subscriptions,'ChatGPT'),'<tr class="account"><td class="provider-cell" colspan="5"><div class="provider">'
    +'<strong>ChatGPT</strong><span class="sub">Private plan</span><span class="sub" aria-hidden="true">·</span>'
    +'<span class="login-value">Private login</span></div></td></tr>');
  // Manual resets start on the first limit row, level with its remaining amount and reset.
  assert.match(rows[0],/70%.*11\/30.*16:00.*<td class="quota-extra" rowspan="2">.*1 available.*First expiry.*12\/10/);
  assert.match(rows[1],/Remaining<\/span><span class="sub ">150 credits<\/span><\/td><td[^>]*>.*Resets at<\/span>.*>Expire 12\/31<\/time><\/td>/);
  assert.doesNotMatch(rows[1],/class="clock"/);
  assert.doesNotMatch(renderDashboard(data).subscriptions,/Expire 12\/31/);
  privateAccounts['chatgpt-pro'].creditBalanceExpiresOn = '2026-02-30';
  assert.equal(renderedRows(renderDashboard(data, privateAccounts).subscriptions,'ChatGPT').length,1);
  delete data['chatgpt-pro'].data.balance;
  privateAccounts['chatgpt-pro'].creditBalanceExpiresOn = '2026-12-31';
  assert.doesNotMatch(renderDashboard(data, privateAccounts).subscriptions,/Expire 12\/31/);
});

test('Google shared windows and Claude Fable follow their full windows even with unordered readings',()=>{
  const weekly = '2026-11-30T20:19:00Z', fiveHour = '2026-11-25T00:00:00Z', other = '2026-11-30T12:42:00Z';
  const window = (name, note, remaining, resetsAt) => ({name, note, remaining, resetsAt});
  const dashboard = renderDashboard({
    google: {data: {rows: [window('5-hour','Claude and GPT models',81,fiveHour), window('Weekly','Claude and GPT models',82,other),
      window('Weekly','Other group',83,other), window('Five-hour','Gemini Models',84,null), window('Weekly','Gemini Models',85,weekly)]}},
    claude: {data: {rows: [window('Weekly','Fable only',91,other), window('Five-hour',null,92,fiveHour), window('Weekly',null,93,weekly)]}}
  });
  assert.equal(renderedRows(dashboard.subscriptions,'Google').length,3);
  assert.equal(renderedRows(dashboard.subscriptions,'Claude').length,2);
  dashboard.toggleFiveHour('google');
  dashboard.toggleFiveHour('claude');
  const {subscriptions} = dashboard;
  const google = renderedRows(subscriptions,'Google');
  assert.equal(google.length,5);
  assert.match(google[0],/Other group.*83%.*06:42/);
  assert.match(google[1],/^<tr>.*>Weekly<span class="limit-detail"> – Gemini<.*85%.*14:19/);
  assert.match(google[2],/^<tr class="continuation">.*>Weekly<span class="limit-detail"> – Claude and GPT<.*82%.*<td><\/td><\/tr>$/);
  assert.match(google[3],/^<tr>.*>5-hour<span class="limit-detail"> – Gemini<.*84%.*18:00/);
  assert.match(google[4],/^<tr class="continuation">.*>5-hour<span class="limit-detail"> – Claude and GPT<.*81%.*<td><\/td><\/tr>$/);
  assert.doesNotMatch(google[2]+google[4],/Resets at|<time/);
  assert.doesNotMatch(subscriptions,/Five-hour|[Mm]odels</);
  const claude = renderedRows(subscriptions,'Claude');
  assert.equal(claude.length,3);
  assert.match(claude[0],/^<tr>.*Weekly.*93%.*14:19/);
  assert.match(claude[1],/^<tr class="continuation">.*>Weekly<span class="limit-detail"> – Fable only<.*91%.*<td><\/td><\/tr>$/);
  assert.doesNotMatch(claude[1],/Resets at|<time/);
  assert.match(claude[2],/^<tr>.*>5-hour<\/span>.*92%.*18:00/);
});

test('unpaired model-specific rows keep their reset, and Anthropic API keeps both credit rows',()=>{
  const reset = '2031-04-06T00:00:00Z';
  const {subscriptions, apis} = renderDashboard({
    google: {data: {rows: [{name:'Weekly',note:'Claude and GPT models',remaining:25,resetsAt:reset}]}},
    'anthropic-api': {data: {rows: [{name:'Monthly',remaining:60,amount:'48.00 USD',resetsAt:reset},
      {name:'Promotional',remaining:30,amount:'12.00 USD',expiries:[{at:reset,amount:'12.00 USD'}]}]}}
  });
  assert.match(renderedRows(subscriptions,'Google')[0],/^<tr>.*Claude and GPT.*25%.*04\/05.*18:00/);
  const anthropic = renderedRows(apis,'Anthropic');
  assert.equal(anthropic.length,2);
  assert.match(anthropic[0],/Monthly.*60%.*\$48<.*18:00/);
  assert.match(anthropic[1],/Promotional.*30%.*\$12<.*18:00/);
});

test('both Google AI Pro accounts get their own grouped rows and a missing second sign-in leaves the first intact',()=>{
  const weekly = '2026-11-30T20:19:00Z', fiveHour = '2026-11-25T00:00:00Z', clock = Date.parse('2026-11-01T12:00:00Z');
  const window = (name, note, remaining, resetsAt) => ({name, note, remaining, resetsAt});
  const reading = (gemini, other) => ({data: {rows: [window('Weekly','Gemini Models',gemini,weekly),
    window('Five-hour','Gemini Models',gemini,fiveHour), window('Weekly','Claude and GPT models',other,null),
    window('5-hour','Claude and GPT models',other,null)]}});
  // Each Google body: its account line, then its limit rows.
  const googleBodies = table => [...table.matchAll(/<tbody aria-label="Google[ "][^>]*>(.*?)<\/tbody>/g)]
    .map(match => [...match[1].matchAll(/<tr[^>]*>.*?<\/tr>/g)].map(row => row[0]));
  // Synthetic placeholder login; the real one stays in the private template.
  const privateAccounts = {'google-secondary': {login: 'second@example.org'}, loginAliases: {'second@example.org': 'Second alias'}};
  const both = renderDashboard({google: reading(85,82), 'google-secondary': reading(40,30)}, privateAccounts, clock);
  assert.equal(both.subscriptionCount, 8);
  const collapsed = googleBodies(both.subscriptions);
  assert.equal(collapsed.length, 2);
  for (const rows of collapsed) {
    assert.equal(rows.length, 3);
    assert.match(rows[0],/^<tr class="account">.*aria-expanded="false"/);
    assert.match(rows[1],/<td class="quota-extra" rowspan="2">/);
    assert.ok(rows.every(row => !row.includes('>5-hour<')));
  }
  both.toggleFiveHour('google-secondary');
  const [primary, secondary] = googleBodies(both.subscriptions);
  assert.equal(primary.join(''), collapsed[0].join(''));
  assert.match(secondary[0],/^<tr class="account">.*aria-expanded="true"/);
  assert.match(secondary[1],/<td class="quota-extra" rowspan="4">/);
  assert.match(secondary[3],/>5-hour<.*40%/);
  both.sandbox.tick();
  assert.equal(googleBodies(both.subscriptions)[1].join(''),secondary.join(''));
  both.toggleFiveHour('google-secondary');
  assert.deepEqual(googleBodies(both.subscriptions),collapsed);
  both.toggleFiveHour('google');
  both.toggleFiveHour('google-secondary');
  const bodies = googleBodies(both.subscriptions);
  assert.equal(bodies.length, 2);
  for (const [[, ...rows], gemini, other] of [[bodies[0],85,82],[bodies[1],40,30]]) {
    assert.equal(rows.length, 4);
    assert.match(rows[0], new RegExp('^<tr>.*>Weekly<span class="limit-detail"> – Gemini<.*'+gemini+'%'));
    assert.match(rows[1], new RegExp('^<tr class="continuation">.*>Weekly<span class="limit-detail"> – Claude and GPT<.*'+other+'%.*<td></td></tr>$'));
    assert.match(rows[2], new RegExp('^<tr>.*>5-hour<span class="limit-detail"> – Gemini<.*'+gemini+'%'));
    assert.match(rows[3], new RegExp('^<tr class="continuation">.*>5-hour<span class="limit-detail"> – Claude and GPT<.*'+other+'%.*<td></td></tr>$'));
  }
  // Live readings need no manual entry, so neither account line has an edit button.
  assert.match(bodies[0][0], /<span aria-hidden="true"><\/span><\/button><\/strong><span class="sub">AI Pro<\/span>/);
  assert.match(bodies[1][0], /<span class="login-value">Second alias<\/span>/);
  assert.doesNotMatch(bodies[0][0]+bodies[1][0], /data-account/);
  assert.doesNotMatch(both.subscriptions, /second@example\.org|[Mm]odels</);

  const missing = renderDashboard({google: reading(85,82),
    'google-secondary': {error:'Usage tool is not installed', lastAttempt:'2026-11-01T11:00:00Z'}}, {}, clock);
  missing.toggleFiveHour('google');
  missing.toggleFiveHour('google-secondary');
  const [first, second] = googleBodies(missing.subscriptions);
  assert.equal(first.join(''), bodies[0].join(''));
  assert.equal(second.length, 3);
  // Without a login or a working connection, the account line shows the plan and the edit button.
  assert.doesNotMatch(second[0], /login-value/);
  assert.match(second[0], /<span class="sub">AI Pro<\/span><button type="button" class="edit" data-account="google-secondary"/);
  assert.match(second[1], /Weekly.*<span class="remaining">—<\/span>/);
  assert.match(renderedCell(second[1],'Updated'), /Usage tool is not installed.*Checked 11\/01 · 05:00/);
});

test('the edit button appears only where an account relies on manual entry',()=>{
  const data = {claude:{data:{rows:[{name:'Weekly',remaining:50}]}}, devin:{data:{rows:[{name:'Weekly',remaining:50}]}}};
  const edit = id => new RegExp('<button type="button" class="edit" data-account="'+id+'"');
  const live = renderDashboard(data);
  assert.doesNotMatch(accountLine(live.subscriptions,'Claude')+accountLine(live.subscriptions,'Devin'),/class="edit"/);
  // No reading at all.
  assert.match(accountLine(live.subscriptions,'Cursor'),edit('cursor'));
  assert.doesNotMatch(live.monthly,/class="edit"/);
  // A recorded reset grant.
  const observed = {claude:{grants:{observedOn:'2026-11-24',items:[{type:'Full',count:1,expiry:'2099-01-01T00:00:00Z'}]}}};
  const recorded = renderDashboard(data,observed).subscriptions;
  assert.match(accountLine(recorded,'Claude'),edit('claude'));
  assert.doesNotMatch(accountLine(recorded,'Devin'),/class="edit"/);
  // A manual window value, even in a collapsed 5-hour row, and a locally changed login.
  const stored = {'usage-overview.account.claude':JSON.stringify({windows:[{},{remaining:30}]}),
    'usage-overview.account.devin':JSON.stringify({login:'Local label'})};
  const manual = renderDashboard(data,{},null,stored).subscriptions;
  assert.match(accountLine(manual,'Claude'),edit('claude'));
  assert.match(accountLine(manual,'Devin'),/<span class="login-value">Local label<\/span>.*class="edit" data-account="devin"/);
});

test('Monthly credits projects only replenishing provider rows from the same readings',()=>{
  const reset = '2031-04-06T00:00:00Z';
  const record = (rows, extra = {}) => ({
    lastSuccess:'2026-11-03T03:05:00Z', error:'Previous reading retained', data:{rows,...extra}
  });
  const data = {
    'elevenlabs-api':record([{name:'Monthly',remaining:45,amount:'450 credits',resetsAt:reset}],{plan:'Creator'}),
    'tavily-api':record([{name:'Billing cycle',remaining:0,amount:'0 credits remaining'},
      {name:'Pay-as-you-go',amount:'Extra usage'},{name:'This key',remaining:90}]),
    'firecrawl-api':record([{name:'Billing period',amount:'3,000 credits per cycle',resetsAt:reset,
      note:'in overage · balance includes any extra credits · team'}],{balance:'-123 credits'}),
    'anthropic-api':record([{name:'Monthly',remaining:60,amount:'24.00 USD',resetsAt:reset},
      {name:'Promotional',amount:'5.00 USD'}]),
    'openai-api':record([{name:'Credit balance',amount:'Billing reading on 2030-12-08'},
      {name:'Monthly budget',amount:'Spending cap'}],{balance:'109.00 USD'}),
    'runway-api':record([],{balance:'150 credits'})
  };
  const {monthly, apis, subscriptions} = renderDashboard(data);
  assert.deepEqual(columns(apis),['Usage','Remaining','Time left','Expires','Resets at','Updated']);
  assert.deepEqual(columns(monthly),['Usage','Remaining','Resets at','Updated']);
  assert.deepEqual(columns(subscriptions),['Usage','Remaining','Resets at','Manual resets','Updated']);
  const [eleven] = renderedRows(monthly,'ElevenLabs');
  const [tavily] = renderedRows(monthly,'Tavily');
  const [firecrawl] = renderedRows(monthly,'Firecrawl');
  const [anthropic] = renderedRows(monthly,'Anthropic');
  assert.match(eleven,/Monthly.*45%.*450 credits.*04\/05.*18:00/);
  assert.match(tavily,/Billing cycle.*0%.*0 credits remaining/);
  assert.match(firecrawl,/Billing period.*3k credits per cycle.*<span class="sub ">Unknown<\/span>.*04\/05.*18:00/);
  assert.match(anthropic,/Monthly.*60%.*\$24</);
  const updated = renderedCell(eleven,'Updated');
  assert.equal(updated,renderedCell(renderedRows(apis,'ElevenLabs')[0],'Updated'));
  assert.match(updated,/<span class="sub ">11\/02 · 21:05<\/span><span class="sub ">Previous reading retained/);
  assert.doesNotMatch(renderedBody(monthly,'ElevenLabs'),/Last good|class="warning"/);
  assert.doesNotMatch(monthly,/Pay-as-you-go|This key|Promotional|in overage|-123 credits|\$109\b|Monthly budget|Runway|OpenAI/);
  assert.match(apis,/class="warning">in overage<.*-123 credits/);
  assert.doesNotMatch(apis,/extra credits/);
  assert.match(apis,/\$109<.*Monthly budget/);
  data['elevenlabs-api'].data.plan = 'Free';
  assert.doesNotMatch(renderDashboard(data).monthly,/ElevenLabs/);
  data['elevenlabs-api'].data.plan = 'Creator';
  data['elevenlabs-api'].data.rows[0].name = 'Annual';
  assert.doesNotMatch(renderDashboard(data).monthly,/ElevenLabs/);
});

test('All APIs keeps calendar-only expiries and separate renewal times, including legacy Anthropic',()=>{
  const at = '2031-01-02T03:00:00Z';
  const data = {
    'x-api':{data:{rows:[{name:'Credit balance',resetsAt:at,expiryDates:[
      {on:'2031-01-02',amount:'15 credits'},{on:'2031-01-12'},{on:'2031-02-30'}
    ]}]}},
    'openai-api':{data:{rows:[{name:'Credit balance',expiresOn:'2031-01-02'}]}},
    'anthropic-api':{data:{rows:[{name:'Promotional',resetsAt:'2031-01-01T21:00:00-06:00',
      expiries:[{at,amount:'10.00 USD'}]}]}}
  };
  const {apis} = renderDashboard(data);
  const [x] = renderedRows(apis,'X API Social platform');
  assert.match(renderedCell(x,'Expires'),/15 credits.*>01\/02<.*>01\/12</);
  assert.doesNotMatch(renderedCell(x,'Expires'),/clock|02\/30|03\/02/);
  assert.match(renderedCell(x,'Resets at'),/01\/01.*21:00/);
  const [openai] = renderedRows(apis,'OpenAI');
  assert.match(renderedCell(openai,'Expires'),/datetime="2031-01-02">01\/02<\/time>/);
  assert.match(renderedCell(openai,'Resets at'),/—/);
  const [anthropic] = renderedRows(apis,'Anthropic');
  assert.match(renderedCell(anthropic,'Expires'),/\$10<.*01\/01.*21:00/);
  assert.match(renderedCell(anthropic,'Resets at'),/—/);
});

test('private records mirror API credits, keep dated notes and annotate an existing subscription',()=>{
  const observedOn = '2026-11-24';
  const data = {
    devin:{data:{rows:[{name:'Weekly',remaining:30}]}},
    'openai-api':{data:{rows:[{name:'Credit balance'}],balance:'109.00 USD'}}
  };
  const records = {
    devin:{plan:'Private Devin plan',renewal:{status:'cancels',on:'2099-11-30'}},
    grokbot:{plan:'Private X Premium plan',renewal:{status:'renews',on:'2099-12-03'}},
    monthlyCredits:[
      {accountId:'openai-api',name:'Monthly',grantAmount:'25 USD',observedOn,renewsOn:'2099-12-01'},
      {accountId:'example-api',provider:'Example <Research>',login:'Alias "A"',name:'Monthly allowance',
        grantAmount:'50 credits',observedRemaining:'40 credits',observedOn,expiresOn:'2099-12-30'},
      {provider:'Other subscription',name:'Monthly credits',grantAmount:'100 credits',observedOn},
      {accountId:'invalid"><img>-api',provider:'Invalid ID',name:'Monthly',observedOn}
    ],
    oneTimeCredits:[
      {accountId:'example-api',name:'Launch award',observedRemaining:'99 credits',observedOn,expiresOn:'2000-01-01'},
      {accountId:'standalone-api',provider:'Standalone',name:'Courtesy credits',observedOn},
      {provider:'Cursor',name:'Credit balance',observedRemaining:'7 USD',observedOn},
      {provider:'Coupon vendor',name:'<b>Coupon</b>',grantAmount:'10 credits',observedOn,redeemBy:'2099-12-01',expiresOn:'2099-12-31'},
      {provider:'Record without observation',name:'Old coupon'}
    ]
  };
  const {subscriptions, apis, apiCount, monthly, oneTime, oneTimeHidden} = renderDashboard(data,records);
  // Devin and X/GrokBot show no plan details; with no reset to label, the cancellation stays beside Devin.
  assert.match(accountLine(subscriptions,'Devin'),/<strong>Devin<\/strong><span class="sub">Cancels on 11\/30<\/span><\/div>/);
  assert.match(renderedRows(subscriptions,'Devin')[0],/Weekly.*30%/);
  // X/GrokBot has no reading here, so it relies on manual entry and offers the edit button.
  assert.match(accountLine(subscriptions,'X/GrokBot'),/<strong>X\/GrokBot<\/strong><button type="button" class="edit" data-account="grokbot"/);
  // Its only pool is Grok Bot, so the limit line leaves the pool name out.
  const grok = note => renderedCell(renderedRows(renderDashboard({grokbot:{data:{rows:[{name:'Weekly',note,remaining:95}]}}}).subscriptions,'X/GrokBot')[0],'Usage');
  assert.equal(grok('Grok Bot'),'<span class="limit-name">Weekly</span>');
  assert.equal(grok('Grok Bot · shared pool'),'<span class="limit-name">Weekly<span class="limit-detail"> – shared pool</span></span>');
  assert.doesNotMatch(subscriptions,/class="sub">[^<]*(Private (Devin|X Premium) plan|Renews on 12\/03)|Grokbot/);
  assert.equal((subscriptions.match(/<strong>Devin<\/strong>/g) || []).length,1);
  data.devin.data.rows[0].resetsAt = '2099-11-30T08:00:00Z';
  const cancelling = renderDashboard(data,records).subscriptions;
  assert.match(accountLine(cancelling,'Devin'),/<strong>Devin<\/strong><\/div>/);
  assert.match(renderedCell(renderedRows(cancelling,'Devin')[0],'Resets at'),/<\/span><span class="labelled-reset"><span class="reset-label">Cancels<\/span> <time[^>]*>11\/30 <span class="clock">02:00/);
  // A reset on another day leaves the cancellation date beside the name.
  data.devin.data.rows[0].resetsAt = '2099-12-01T08:00:00Z';
  const later = renderDashboard(data,records).subscriptions;
  assert.match(accountLine(later,'Devin'),/<strong>Devin<\/strong><span class="sub">Cancels on 11\/30<\/span>/);
  assert.doesNotMatch(renderedBody(later,'Devin'),/reset-label/);
  delete data.devin.data.rows[0].resetsAt;
  assert.equal(apiCount,renderDashboard({}).apiCount+2);
  assert.match(apis,/Example &lt;Research&gt;.*Alias &quot;A&quot;.*data-account="example-api"/);
  assert.match(apis,/Standalone.*Courtesy credits/);
  assert.match(apis,/Launch award.*01\/01.*Expired · dated note/);
  assert.doesNotMatch(apis,/99 credits|Coupon vendor|Invalid ID|Other subscription/);
  assert.match(monthly,/Example &lt;Research&gt;.*50 credits\/mo.*40 credits<\/span>.*>User 11\/24</);
  assert.match(monthly,/Other subscription.*100 credits\/mo/);
  const [openai] = renderedRows(monthly,'OpenAI');
  assert.match(renderedCell(openai,'Usage'),/ – \$25\/mo/);
  assert.equal(renderedCell(openai,'Remaining'),'<span class="sub ">Unknown</span>');
  assert.match(renderedCell(openai,'Resets at'),/>12\/01<\/time>/);
  assert.equal(renderedCell(openai,'Updated'),'<span class="sub ">User 11/24</span>');
  assert.match(renderedRows(apis,'OpenAI')[1],/\$25\/mo.*<span class="sub ">Unknown<\/span>/);
  assert.doesNotMatch(monthly,/\$109\b|Launch award|Standalone|data-account/);
  assert.equal(oneTimeHidden,false);
  assert.match(oneTime,/Cursor.*<span class="balance">\$7<\/span>/);
  assert.doesNotMatch(monthly+oneTime,/observed</);
  assert.match(oneTime,/&lt;b&gt;Coupon&lt;\/b&gt;.*Redeem by.*12\/01.*Credit expires.*12\/31/);
  assert.doesNotMatch(oneTime,/<b>Coupon|Record without observation|Standalone/);
  const empty = renderDashboard({});
  assert.equal(empty.oneTimeHidden,true);
  assert.match(empty.monthly,/No monthly credit readings yet/);

  data['openai-api'].data.rows.push({name:'Monthly',remaining:50,amount:'12.50 USD'});
  const exact = renderDashboard(data,records);
  assert.match(renderedRows(exact.monthly,'OpenAI')[0],/50%.*\$13</);
  assert.doesNotMatch(exact.apis+exact.monthly,/\$25\/mo|per month/);
});

test('Devin keeps the recorded cancellation date after it passes',()=>{
  const now = Date.parse('2026-11-25T12:00:00Z');
  const records = {devin:{renewal:{status:'cancels',on:'2026-11-24'}}};
  for (const reset of ['2026-11-30T08:00:00Z','2026-11-24T08:00:00Z']) {
    const data = {devin:{data:{rows:[{name:'Weekly',remaining:30,resetsAt:reset}]}}};
    const {subscriptions} = renderDashboard(data,records,now);
    assert.match(accountLine(subscriptions,'Devin'),/<strong>Devin<\/strong><span class="sub">Cancellation date 11\/24<\/span>/);
    assert.doesNotMatch(renderedCell(renderedRows(subscriptions,'Devin')[0],'Resets at'),/reset-label/);
  }
});

test('v0 monthly credits, linked OpenAI renewal and manual provider snapshots stay distinct',()=>{
  const privateData = {
    'openai-api':{monthlyRenewalDay:6},
    monthlyCredits:['Minutes','AI credits'].map(name=>({
      name,provider:'Editor',login:'Private login',observedOn:'2001-01-01',observedRemaining:'123 units',
      source:'provider',renewsOn:'2001-02-01'
    }))
  };
  const {monthly,apis} = renderDashboard({
    'v0-api':{data:{rows:[{name:'Monthly',amount:'5 USD'},{name:'On-demand',amount:'20 USD'}]}},
    'openai-api':{data:{rows:[{name:'Monthly',amount:'100 USD',expiresOn:'2099-12-06'}]}}
  },privateData);
  assert.match(monthly,/\$5\b/);
  assert.doesNotMatch(monthly,/On-demand|\$20|123 units/);
  assert.match(apis,/On-demand.*\$20/);
  assert.match(renderedRows(monthly,'OpenAI')[0],/12\/06.*Expected renewal/);
  assert.equal(renderedRows(monthly,'Editor').length,2);
  assert.match(monthly,/<span class="sub ">Unknown<\/span>.*<span class="sub ">01\/01<\/span>/);
  assert.doesNotMatch(monthly,/Provider checked/);
  assert.doesNotMatch(apis,/Private login/);
});

test('countdowns show days from two days, then hours, then hours and minutes, with colors by days',()=>{
  const now = Date.parse('2031-03-10T12:00:00Z');
  const state = (ms, scale = 'subscription') => plain(context.countdownState({at:now+ms},scale,now));
  const H = 36e5, D = 24*H;
  assert.deepEqual(state(12*D+5*H),{text:'12 days',level:''});
  assert.deepEqual(state(3*D+23*H),{text:'3 days',level:'near'});
  assert.deepEqual(state(2*D),{text:'2 days',level:'soon'});
  assert.deepEqual(state(2*D-6e4),{text:'47 hr',level:'urgent'});
  assert.deepEqual(state(D+12*H),{text:'36 hr',level:'urgent'});
  assert.deepEqual(state(D),{text:'24 hr',level:'urgent'});
  assert.deepEqual(state(23*H+59*6e4),{text:'23 hr',level:'urgent'});
  assert.deepEqual(state(6*H),{text:'6 hr',level:'urgent'});
  assert.deepEqual(state(5*H+59*6e4+59e3),{text:'5 hr 59 min',level:'urgent'});
  assert.deepEqual(state(H+6e4),{text:'1 hr 1 min',level:'urgent'});
  assert.deepEqual(state(H),{text:'1 hr',level:'urgent'});
  assert.deepEqual(state(2*H+30e3),{text:'2 hr',level:'urgent'});
  assert.deepEqual(state(42*6e4),{text:'42 min',level:'urgent'});
  assert.deepEqual(state(2e4),{text:'1 min',level:'urgent'});
  assert.deepEqual(state(2*H,'plain'),{text:'2 hr',level:''});
  assert.equal(state(0),null);
  assert.equal(state(4*D,'subscription').level,'');
  assert.equal(state(5*D+H,'api').level,'near');
  assert.equal(state(4*D,'api').level,'near');
  assert.equal(state(3*D+H,'api').level,'soon');
  assert.equal(state(2*D,'api').level,'soon');
  assert.equal(state(D+H,'api').level,'urgent');
  assert.equal(state(6*D,'api').level,'');
  // Calendar-only dates count Mexico City days: 06:00 UTC is midnight there.
  const today = Date.parse('2031-03-10T06:30:00Z');
  assert.deepEqual(plain(context.countdownState({on:'2031-03-10'},'api',today)),{text:'Today',level:'urgent'});
  assert.deepEqual(plain(context.countdownState({on:'2031-03-13'},'api',today)),{text:'3 days',level:'soon'});
  assert.equal(context.countdownState({on:'2031-03-09'},'api',today),null);
  assert.equal(context.countdownState({on:'2031-03-10'},'api',Date.parse('2031-03-10T05:59:00Z')).text,'Tomorrow');
  assert.equal(context.countdownState({on:'2031-03-12'},'api',today).text,'2 days');
});

test('countdown targets follow the displayed reset or expiry and API rows use the soonest one',()=>{
  context.html=String;
  assert.equal(context.cityWallTime('2026-12-05T12:00'),Date.parse('2026-12-05T18:00:00Z'));
  assert.ok(Number.isNaN(context.cityWallTime('2026-12-05 12:00')));
  assert.deepEqual(plain(context.deadline(context.resetTarget({name:'Weekly'},{resetsAt:'2099-12-05T12:00'}))),{at:Date.parse('2099-12-05T18:00:00Z')});
  const promotional = {name:'Promotional',resetsAt:'2099-08-12T00:00:00Z',expiries:[{at:'2099-08-12T00:00:00Z'}]};
  assert.deepEqual(plain(context.resetTarget(promotional,{},'anthropic-api')),{});
  const row = {name:'Credit balance',expiresOn:'2099-01-12',expiries:[{at:'2000-01-01T00:00:00Z'},{at:'2099-01-02T03:00:00Z'}],expiryDates:[{on:'2099-01-05'}]};
  assert.deepEqual(plain(context.soonest([{at:'2099-02-01T00:00:00Z'},...context.expiryTargets(row)])),{at:Date.parse('2099-01-02T03:00:00Z')});
  assert.deepEqual(plain(context.soonest([{},...context.expiryTargets({expiresOn:'2099-01-12'})])),{on:'2099-01-12'});
  assert.equal(context.soonest([{},{at:'2000-01-01T00:00:00Z'},{on:'2099-02-30'}]),null);
  const clock = Date.parse('2031-03-10T12:00:00.500Z'), at = clock+90*864e5;
  assert.equal(context.countdown([{at:new Date(at).toISOString()},{at:'2000-01-01T00:00:00Z'},{}],'subscription',clock),
    '<span class="countdown ">90 days</span>');
  assert.equal(context.countdown([{},{at:'2000-01-01T00:00:00Z'}],'api'),'');
  // A deadline passing between selection and formatting must not break rendering.
  assert.equal(context.countdown([{at:new Date(clock+1).toISOString()}],'api',clock+1),'');
  const later = {at:Date.parse('2099-01-02T03:00:00Z')};
  assert.deepEqual(plain(context.nextTime([{at:Date.parse('2099-01-01T00:00:00Z')},later],Date.parse('2099-01-01T00:00:00Z'))),later);
  // Noon in Mexico City: a timed reset at 13:00 comes before an expiry dated today.
  const noon = Date.parse('2099-01-05T18:00:00Z'), reset = {at:Date.parse('2099-01-05T19:00:00Z')};
  assert.deepEqual(plain(context.nextTime([{on:'2099-01-05'},reset],noon)),reset);
  assert.deepEqual(plain(context.nextTime([{on:'2099-01-05'},reset],reset.at)),{on:'2099-01-05'});
  assert.deepEqual(plain(context.nextTime([{on:'2099-01-05'},{at:Date.parse('2099-01-06T07:00:00Z')}],noon)),{on:'2099-01-05'});
});

test('bars turn yellow below 30 percent and red below 10 percent',()=>{
  assert.match(context.remainingCell(30),/^<span class="meter">/);
  assert.match(context.remainingCell(29.5),/^<span class="meter low">.*width:29.5%/);
  assert.match(context.remainingCell(10),/^<span class="meter low">/);
  assert.match(context.remainingCell(9),/^<span class="meter critical">.*width:9%/);
  // An empty bar is tinted red through its track.
  assert.match(context.remainingCell(0),/^<span class="meter critical"><span class="track known"/);
  assert.match(page,/\.meter\.critical \.track\.known\{background:#[0-9a-f]{6}\}/);
  assert.match(context.remainingCell(null),/^<span class="meter">/);
});

test('rendered tables place countdowns beside resets, and one API column covers resets or expiries',()=>{
  const clock = Date.parse('2031-03-10T12:00:00Z');
  const soon = new Date(clock+2*864e5+36e5).toISOString();
  const later = new Date(clock+40*864e5).toISOString();
  const dashboard = renderDashboard({
    claude:{data:{rows:[{name:'Weekly',remaining:20,resetsAt:soon},
      {name:'Five-hour',remaining:50,resetsAt:new Date(clock+2*36e5).toISOString()}]}},
    'elevenlabs-api':{data:{plan:'Creator',rows:[{name:'Monthly',remaining:5,resetsAt:soon}]}},
    'x-api':{data:{rows:[{name:'Credit balance',expiries:[{at:soon,amount:'5 USD'}]}]}},
    'anthropic-api':{data:{rows:[{name:'Monthly',remaining:80,resetsAt:later}]}}
  },{},clock);
  dashboard.toggleFiveHour('claude');
  const {subscriptions, apis, monthly} = dashboard;
  const [claude, fiveHour] = renderedRows(subscriptions,'Claude');
  assert.match(renderedCell(claude,'Resets at'),/^<span class="countdown soon"[^>]*>2 days<\/span><time/);
  // Five-hour countdowns stay uncolored.
  assert.match(renderedCell(fiveHour,'Resets at'),/^<span class="countdown ">2 hr<\/span><time/);
  assert.match(renderedCell(claude,'Remaining'),/class="meter low"/);
  const [eleven] = renderedRows(monthly,'ElevenLabs');
  assert.match(renderedCell(eleven,'Resets at'),/countdown soon[^>]*>2 days</);
  assert.match(renderedCell(eleven,'Remaining'),/class="meter critical"/);
  const [elevenApi] = renderedRows(apis,'ElevenLabs');
  assert.match(renderedCell(elevenApi,'Time left'),/countdown soon[^>]*>2 days</);
  assert.doesNotMatch(renderedCell(elevenApi,'Resets at')+renderedCell(elevenApi,'Expires'),/countdown/);
  const [x] = renderedRows(apis,'X API Social platform');
  assert.match(renderedCell(x,'Time left'),/countdown soon[^>]*>2 days</);
  const [anthropic] = renderedRows(apis,'Anthropic');
  assert.match(renderedCell(anthropic,'Time left'),/countdown "[^>]*>40 days</);
  assert.equal(renderedCell(renderedRows(apis,'Tavily')[0],'Time left'),'<span class="unknown">—</span>');
});

test('an open page redraws every minute: countdowns, colors, provider order and short dates follow the clock',()=>{
  const clock = Date.parse('2031-03-10T12:00:00Z'), M = 6e4, H = 36e5, D = 24*H, at = ms => new Date(clock+ms).toISOString();
  const page = renderDashboard({
    'chatgpt-pro':{data:{rows:[{name:'Weekly',remaining:50,resetsAt:at(2*D)}],resets:1,grants:[{type:'Full',count:1,expiry:at(2*D+2*H)}]}},
    claude:{data:{rows:[{name:'Weekly',remaining:50,resetsAt:at(30*M)},{name:'Five-hour',remaining:50,resetsAt:at(2*H)}]}},
    // A daily window never orders providers, however soon it resets.
    devin:{data:{rows:[{name:'Daily',remaining:50,resetsAt:at(H)},{name:'Weekly',remaining:50,resetsAt:at(6*D)}]}}
  },{},clock);
  const order = table => [...table.matchAll(/<tbody aria-label="([^ "]+)/g)].map(match => match[1]);
  assert.deepEqual(order(page.subscriptions),['Claude','ChatGPT','Devin','Google','Google','X/GrokBot','Cursor','ZAI']);
  page.toggleFiveHour('claude');
  let [weekly, fiveHour] = renderedRows(page.subscriptions,'Claude');
  assert.match(renderedCell(weekly,'Resets at'),/^<span class="countdown urgent">30 min<\/span><time[^>]*>Mon <span class="clock">06:30</);
  assert.match(renderedCell(fiveHour,'Resets at'),/^<span class="countdown ">2 hr<\/span><time[^>]*><span class="clock">08:00</);
  assert.match(renderedCell(renderedRows(page.subscriptions,'ChatGPT')[0],'Manual resets'),/<span class="tone soon">Full </);
  page.setClock(clock+3*H);
  page.sandbox.tick();
  const later = page.elements['#subscription-table'].innerHTML;
  assert.deepEqual(order(later),['ChatGPT','Devin','Claude','Google','Google','X/GrokBot','Cursor','ZAI']);
  [weekly, fiveHour] = renderedRows(later,'Claude');
  // Passed resets lose their countdown and show the date again.
  assert.match(renderedCell(weekly,'Resets at'),/^<time[^>]*>03\/10 <span class="clock">06:30</);
  assert.match(renderedCell(fiveHour,'Resets at'),/^<time[^>]*>03\/10 <span class="clock">08:00</);
  assert.match(renderedCell(renderedRows(later,'ChatGPT')[0],'Manual resets'),/<span class="tone urgent">Full </);
});

test('manual reset lines take the All APIs countdown colors as their expiry approaches',()=>{
  context.html=String;
  const now = Date.now(), H = 36e5, D = 24*H, at = ms => new Date(now+ms).toISOString();
  const items = [{type:'Full',count:1,expiry:at(10*D)},{type:'Full',count:1,expiry:null},{type:'Full',count:1,expiry:at(12*H)},
    {type:'Fable Only',count:2,expiry:at(4*D+H)},{type:'Full',count:1,expiry:at(2*D+12*H)}];
  const lines = context.typedGrants(items,7).split('</div>');
  assert.match(lines[0],/^<div class="grant"><span class="tone urgent">Full <time/);
  assert.match(lines[1],/<span class="tone soon">Full </);
  assert.match(lines[2],/<span class="tone near">Fable Only ×2 </);
  assert.match(lines[3],/<span class="tone ">Full </);
  assert.match(lines[4],/<span class="tone ">Full No expiry<\/span>$/);
  assert.match(lines[5],/<span class="tone ">Reset Expiry unknown<\/span>$/);
  assert.match(context.resetDetails({id:'none'},{resets:2,expiry:at(2*D+H)},{}).content,
    /^2 available<br><span class="tone soon">First expiry <time/);
  assert.match(context.resetDetails({id:'none'},{},{resets:1,expiry:'2099-01-01T00:00'}).content,/<span class="tone ">First expiry <time/);
});

test('5-hour resets show only the time and weekly resets their weekday while that cannot be mistaken',()=>{
  context.html=String;
  const now = Date.now(), H = 36e5;
  const at = new Date(now+3*H).toISOString(), shown = context.formatReset(at);
  assert.match(context.windowTime({name:'Five-hour',resetsAt:at},{}),new RegExp('<time class="reset" datetime="'+at+'"><span class="clock">'+shown.time+'</span></time>'));
  const weekday = new Intl.DateTimeFormat('en-US',{weekday:'short',timeZone:'America/Mexico_City'}).format(new Date(now+3*H));
  assert.match(context.windowTime({name:'Weekly',resetsAt:at},{}),new RegExp('>'+weekday+' <span class="clock">'+shown.time+'<'));
  // Further away or already passed, the date comes back; monthly resets always keep it.
  assert.match(context.windowTime({name:'Five-hour',resetsAt:'2099-01-02T03:00:00Z'},{}),/>01\/01 <span class="clock">21:00</);
  assert.match(context.windowTime({name:'Weekly',resetsAt:'2000-01-02T03:00:00Z'},{}),/>01\/01 <span class="clock">21:00</);
  assert.match(context.windowTime({name:'Monthly',resetsAt:at},{}),new RegExp('>'+shown.date+' <span class="clock">'));
});

test('providers are ordered by their next weekly or monthly reset, and All APIs by time left',()=>{
  const clock = Date.parse('2031-03-10T12:00:00Z'), H = 36e5, D = 24*H, at = ms => new Date(clock+ms).toISOString();
  const dashboard = renderDashboard({
    'chatgpt-pro':{data:{rows:[{name:'Weekly',remaining:50,resetsAt:at(5*D)},{name:'Five-hour',remaining:50,resetsAt:at(H)}]}},
    claude:{data:{rows:[{name:'Weekly',remaining:50,resetsAt:at(2*D)},{name:'Five-hour',remaining:50,resetsAt:at(3*H)}]}},
    // A sooner 5-hour reset does not move a provider up.
    zai:{data:{rows:[{name:'Weekly',remaining:50,resetsAt:at(6*D)},{name:'Five-hour',remaining:50,resetsAt:at(10*6e4)}]}},
    cursor:{data:{rows:[{name:'Monthly',note:'Cursor Models pool',remaining:50,resetsAt:at(D)}]}},
    'elevenlabs-api':{data:{plan:'Creator',rows:[{name:'Monthly',remaining:50,resetsAt:at(20*D)}]}},
    'anthropic-api':{data:{rows:[{name:'Monthly',remaining:50,resetsAt:at(D)}]}},
    'x-api':{data:{rows:[{name:'Credit balance',expiries:[{at:at(3*D),amount:'5 USD'}]}]}}
  },{},clock);
  const order = table => [...table.matchAll(/<tbody aria-label="([^"]+)"/g)].map(match => match[1]);
  const collapsedOrder = order(dashboard.subscriptions);
  dashboard.toggleFiveHour('claude');
  const {subscriptions, apis, monthly} = dashboard;
  assert.deepEqual(order(subscriptions),collapsedOrder);
  assert.deepEqual(order(subscriptions).map(label => label.split(' ')[0]),['Cursor','Claude','ChatGPT','ZAI','Google','Google','Devin','X/GrokBot']);
  // Rows within a provider keep their order.
  assert.match(renderedRows(subscriptions,'Claude')[0],/Weekly/);
  assert.deepEqual(order(apis),['Anthropic Claude · direct API','X API Social platform','ElevenLabs Creator','Vercel v0 v0 credits',
    'X API Second developer app','OpenAI ChatGPT · direct API','Runway Direct API','Tavily Research API','Firecrawl Crawl &amp; extract API']);
  assert.deepEqual(order(monthly),['Anthropic Claude · direct API','ElevenLabs Creator']);
  // Mexico City is 6 hours behind UTC and 2031-03-10 is a Monday.
  assert.match(renderedCell(renderedRows(subscriptions,'Claude')[0],'Resets at'),/>Wed <span class="clock">06:00</);
  assert.match(renderedCell(renderedRows(subscriptions,'Claude')[1],'Resets at'),/"><span class="clock">09:00</);
  assert.match(renderedCell(renderedRows(subscriptions,'Cursor')[0],'Resets at'),/>03\/11 <span class="clock">06:00</);
});

test('a subscription with only a five-hour window can still be opened',()=>{
  const dashboard = renderDashboard({
    devin:{data:{rows:[{name:'5-hour',remaining:21}]}},
    'tavily-api':{data:{rows:[{name:'5-hour',remaining:22}]}}
  });
  const collapsed = renderedRows(dashboard.subscriptions,'Devin');
  assert.equal(collapsed.length,1);
  assert.match(accountLine(dashboard.subscriptions,'Devin'),/data-five-hour="devin" aria-expanded="false"/);
  assert.doesNotMatch(renderedBody(dashboard.subscriptions,'Devin'),/>5-hour<|21%/);
  assert.match(renderedRows(dashboard.apis,'Tavily')[0],/>5-hour<.*22%/);
  dashboard.toggleFiveHour('devin');
  assert.match(renderedBody(dashboard.subscriptions,'Devin'),/aria-expanded="true".*>5-hour<.*21%/);
});

test('calendar-only weekly resets show the weekday while it identifies a Mexico City date',()=>{
  const dashboard = renderDashboard({}, {oneTimeCredits:[{
    accountId:'x-api',name:'Weekly allowance',observedOn:'2031-03-05',renewsOn:'2031-03-12',expiresOn:'2031-03-12'
  }]}, Date.parse('2031-03-06T03:00:00Z'));
  const row = () => renderedRows(dashboard.elements['#api-table'].innerHTML,'X API Social platform')
    .find(row => row.includes('Weekly allowance'));
  const date = '<time class="reset" datetime="2031-03-12">03/12</time>';
  const weekday = '<time class="reset" datetime="2031-03-12">Wed</time>';
  assert.equal(renderedCell(row(),'Resets at'),date); // It is still Wednesday a week earlier in Mexico City.

  dashboard.setClock(Date.parse('2031-03-11T03:00:00Z'));
  dashboard.sandbox.tick();
  assert.equal(renderedCell(row(),'Resets at'),weekday);
  assert.ok(renderedCell(row(),'Expires').includes(date));

  dashboard.setClock(Date.parse('2031-03-13T03:00:00Z'));
  dashboard.sandbox.tick();
  assert.equal(renderedCell(row(),'Resets at'),weekday);
  assert.match(renderedCell(row(),'Time left'),/>Today</);

  dashboard.setClock(Date.parse('2031-03-13T06:00:00Z'));
  dashboard.sandbox.tick();
  assert.equal(renderedCell(row(),'Resets at'),date);
});

test('All APIs orders grant expiries even when their rows have short reset windows',()=>{
  const clock = Date.parse('2031-03-10T12:00:00Z');
  const {apis} = renderDashboard({
    'x-api':{data:{rows:[{name:'Daily bonus',expiresOn:'2031-03-10'}]}},
    'runway-api':{data:{rows:[{name:'Hourly grant',resetsAt:'2031-03-10T13:00:00Z',
      expiries:[{at:'2031-03-12T12:00:00Z'}]}]}},
    'anthropic-api':{data:{rows:[{name:'Monthly',resetsAt:'2031-03-13T12:00:00Z'}]}},
    'elevenlabs-api':{data:{rows:[{name:'Five-hour',resetsAt:'2031-03-10T14:00:00Z',
      expiryDates:[{on:'2031-03-14'}]}]}},
    'tavily-api':{data:{rows:[{name:'Daily',resetsAt:'2031-03-10T12:30:00Z'}]}}
  },{},clock);
  const order = [...apis.matchAll(/<tbody aria-label="([^"]+)"/g)].map(match => match[1]);
  assert.deepEqual(order.slice(0,4).map(label => label.split(' ')[0]),['X','Runway','Anthropic','ElevenLabs']);
  assert.match(renderedCell(renderedRows(apis,'X API Social platform')[0],'Time left'),/>Today</);
  assert.match(renderedCell(renderedRows(apis,'Runway')[0],'Time left'),/>1 hr</);
  assert.match(renderedCell(renderedRows(apis,'ElevenLabs')[0],'Time left'),/>2 hr</);
  assert.match(renderedCell(renderedRows(apis,'Tavily')[0],'Time left'),/>30 min</);
});

test('recorded amounts, the Updated column and uncolored countdowns stay plain',()=>{
  const {oneTime} = renderDashboard({},{oneTimeCredits:[
    {provider:'Example',name:'Grant offer',observedRemaining:'Two 10 USD offers listed',observedOn:'2026-11-24',source:'provider'}]});
  assert.match(oneTime,/<span class="balance">Two \$10<\/span>.*<span class="sub ">11\/24<\/span>/);
  assert.match(page,/\.countdown\{[^}]*\}/);
  assert.doesNotMatch(page.match(/\.countdown\{[^}]*\}/)[0],/font-weight/);
  assert.match(page,/\.countdown:is\(\.near,\.soon,\.urgent\)\{font-weight:600\}/);
});

test('amounts show whole dollars, round thousands as k and monthly amounts as /mo',()=>{
  assert.equal(context.amountText('100.00 of 100.00 USD'),'$100 of $100');
  assert.equal(context.amountText('99.99 of 100.00 USD'),'$100 of $100');
  assert.equal(context.amountText('6.78 USD prepaid · 7.56 USD free'),'$7 prepaid · $8 free');
  assert.equal(context.amountText('Billing reading 1,109.04 USD on 2026-11-24'),'Billing reading $1,109 on 2026-11-24');
  assert.equal(context.amountText('$0.01 spent'),'$0 spent');
  assert.equal(context.amountText('$1,000.40 left'),'$1k left');
  assert.equal(context.amountText('10,000 credits per month'),'10k credits/mo');
  assert.equal(context.amountText('143 of 1,000 plan credits used'),'143 of 1k plan credits used');
  assert.equal(context.amountText('2,000,000 tokens · 250,000 more'),'2M tokens · 250k more');
  // Only whole round thousands shorten.
  assert.equal(context.amountText('4,399 of 254,113 credits · 1,500,000 · 1,000,500 · 1,800 · 63,000.72'),
    '4,399 of 254,113 credits · 1,500,000 · 1,000,500 · 1,800 · 63,000.72');
  assert.equal(context.amountText('-5 USD'),'-$5');
  assert.equal(context.amountText('USD 5 left'),'$5 left');
  assert.equal(context.amountText('50 credits'),'50 credits');
});

test('private settings can hide providers and their linked credit rows',()=>{
  const data = {devin:{data:{rows:[{name:'Weekly', remaining:50}]}}, 'x-app-api':{data:{rows:[{name:'Credits', remaining:50}]}}};
  const result = renderDashboard(data, {hiddenProviders:['devin','x-app-api'],
    monthlyCredits:[{accountId:'x-app-api',provider:'Hidden account',name:'Monthly',observedOn:'2026-11-30'}]});
  assert.equal(result.subscriptionCount, 7);
  assert.equal(result.apiCount, 8);
  assert.doesNotMatch(result.subscriptions, /Devin/);
  assert.doesNotMatch(result.apis, /Second developer app/);
  assert.doesNotMatch(result.monthly, /Hidden account/);
});

test('manual time uses the selected zone across daylight-saving changes',()=>{
  const context = renderDashboard({}, {timeZone:'America/New_York'}).sandbox;
  assert.equal(context.cityWallTime('2026-03-08T03:30'), Date.parse('2026-03-08T07:30:00Z'));
  assert.ok(Number.isNaN(context.cityWallTime('2026-03-08T02:30')));
  assert.equal(context.cityWallTime('2026-11-01T01:30'), Date.parse('2026-11-01T05:30:00Z'));
});
