const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(process.env.YAM_TEST_HOSTED_JS || path.join(__dirname, '../static/hosted.js'), 'utf8');
const start = source.indexOf('function playgroundModelReadiness(');
assert.ok(start >= 0, 'Readiness must be visible before task submission');
const context = vm.createContext({});
vm.runInContext(source.slice(start, source.indexOf('function playgroundEntryModel(', start)), context);
const view = (state, ready, provider = 'dream') => context.playgroundModelReadiness({schema:'clawmetry.model-runtime.v1',state,ready}, provider);
assert.equal(context.playgroundModelReadiness(null, 'dream'), null);
assert.equal(context.playgroundModelReadiness({state:'ready',ready:true}, 'dream'), null);
assert.equal(view('preparing', false, 'openai'), null);
for (const state of ['preparing','waiting','retrying','unavailable','stopped','unknown']) {
  assert.equal(view(state, false).ready, false);
  assert.ok(view(state, false).message.length > 10);
}
assert.match(view('preparing', false).message, /write your task/);
assert.equal(view('ready', true, 'dream_flash').ready, true);
assert.equal(view('ready', false).ready, false);
assert.match(view('ready', false).message, /warming up/);
assert.equal(view('preparing', true).ready, false);
assert.match(view('unavailable', false).message, /Reload/);
const elements = {};
const $ = id => elements[id] ||= {value:'dream',dataset:{},hidden:false,textContent:''};
const ui = vm.createContext({$, playgroundModelReadiness:context.playgroundModelReadiness,
  modelRuntime:{schema:'clawmetry.model-runtime.v1',state:'preparing',ready:false},
  window:{}, csrf:'fixture',ended:false,active:false,submitting:false,ownRunLive:false,
  conversationSharingAllowed:true, runVideoEmail:{busy(){}},updateRunLabel(){}});
const buttonsStart = source.indexOf('  function buttons()');
vm.runInContext(source.slice(buttonsStart, source.indexOf('  let savedKeyProviders', buttonsStart)), ui);
ui.buttons();
assert.equal($('run').disabled, true);
assert.equal($('openLocalRun').disabled, false); // Model choices remain accessible during warming.
assert.equal($('modelReadiness').hidden, false);
$('provider').value = 'openai';ui.buttons();
assert.equal($('run').disabled, false);
assert.equal($('modelReadiness').hidden, true);
$('provider').value = 'dream';ui.modelRuntime = {schema:'clawmetry.model-runtime.v1',state:'ready',ready:true};ui.buttons();
assert.equal($('run').disabled, false);
assert.match($('modelReadiness').textContent, /ready/);
ui.active = true;ui.buttons();
assert.equal($('run').disabled, true);
assert.equal($('modelReadiness').hidden, true);
const theme = fs.readFileSync(path.join(__dirname, '../static/meeting.css'), 'utf8');
const statusRule = theme.match(/[^{}]*#modelReadiness[^{}]*\{([^}]+)\}/)?.[1];
const statusColor = statusRule?.match(/color:(#[0-9a-f]{6})/i)?.[1] || theme.match(/--muted:(#[0-9a-f]{6})/i)[1];
const background = theme.match(/--meeting-bg:(#[0-9a-f]{6})/i)[1];
const luminance = hex => {
  const rgb = hex.slice(1).match(/../g).map(value => parseInt(value,16)/255)
    .map(value => value <= .04045 ? value/12.92 : ((value+.055)/1.055)**2.4);
  return rgb[0]*.2126 + rgb[1]*.7152 + rgb[2]*.0722;
};
const light = Math.max(luminance(statusColor),luminance(background));
const dark = Math.min(luminance(statusColor),luminance(background));
assert.ok((light+.05)/(dark+.05)>=4.5, 'Readiness text must remain readable on the meeting background');
console.log('Model readiness checks passed');
