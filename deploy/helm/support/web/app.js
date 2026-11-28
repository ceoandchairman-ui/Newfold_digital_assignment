// Customer login and chat. Talks to the fat backend on the same address.
// Everything the server sends is shown as plain text, never as HTML.
// The session id works like a login token: it lives only in this page's memory, never in the URL
// or browser storage, so reloading the page signs you out.
'use strict';

const $ = (selector) => document.querySelector(selector);
let sessionId = null;
let busy = false;

function randomId() {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

async function api(path, body) {
  let response;
  try {
    response = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
  } catch {
    return { status: 0, data: {}, wait: null };
  }
  let data = {};
  try { data = await response.json(); } catch { /* not JSON: only the status matters */ }
  return { status: response.status, data, wait: response.headers.get('Retry-After') };
}

function problem({ status, data, wait }) {
  const later = wait ? ` Please try again in ${wait} seconds.` : ' Please try again shortly.';
  if (status === 0) return 'The service could not be reached. Check your connection and try again.';
  if (status === 429) return 'Too many attempts.' + later;
  if (status === 503) return 'The service is busy or unavailable.' + later;
  if (status === 409) return 'That message is still being processed.';
  if (status === 422) return 'Please check what you entered.';
  return typeof data.message === 'string' ? data.message : 'Something went wrong. Please try again.';
}

function add(kind, text) {
  const item = document.createElement('div');
  item.className = 'msg ' + kind;
  item.textContent = text;
  $('#log').append(item);
  $('#log').scrollTop = $('#log').scrollHeight;
  return item;
}

function setBusy(value) {
  busy = value;
  $('#send-button').disabled = value;
  $('#end').disabled = value;
}

function showLogin(message) {
  sessionId = null;
  setBusy(false);
  $('#chat-page').hidden = true;
  $('#login-page').hidden = false;
  $('#who').textContent = '';
  $('#log').replaceChildren();
  $('#login').reset();
  $('#ident-label').textContent = 'Phone number';
  $('#login-error').textContent = message || '';
  $('#login-error').hidden = !message;
}

function showChat() {
  $('#login-page').hidden = true;
  $('#chat-page').hidden = false;
  $('#who').textContent = 'Verified';
  add('bot', 'Hi, you are verified. How can I help?');
  $('#text').focus();
}

// One reply from /chat or /approve.
function showResult(result) {
  if (result.reply) add(result.escalated ? 'sys' : 'bot', result.reply);
  if (result.pending_approval) askApproval(result.pending_approval);
}

function askApproval(pending) {
  const box = document.createElement('div');
  box.className = 'confirm';
  const title = document.createElement('strong');
  title.textContent = 'Please confirm';
  const question = document.createElement('p');
  question.textContent = typeof pending === 'string' ? pending : String(pending.question || 'Confirm this payment?');
  const actions = document.createElement('div');
  actions.className = 'actions';
  const yes = document.createElement('button');
  yes.type = 'button';
  yes.textContent = 'Yes, pay';
  const no = document.createElement('button');
  no.type = 'button';
  no.className = 'ghost';
  no.textContent = 'No, cancel';

  async function decide(approved) {
    if (busy) return;
    const mine = sessionId;
    yes.disabled = no.disabled = true; // one answer per question
    setBusy(true);
    const waiting = add('bot', 'Working on it…');
    const answer = await api('/approve', { session_id: mine, approved });
    if (mine !== sessionId) return;
    waiting.remove();
    setBusy(false);
    if (answer.status === 401) return showLogin('Your session ended. Please verify again.');
    if (answer.status === 200) return showResult(answer.data);
    // The outcome is unknown. Never invite a blind second payment.
    add('sys', problem(answer) + ' Before trying to pay again, ask whether the bill has been paid.');
  }

  yes.addEventListener('click', () => decide(true));
  no.addEventListener('click', () => decide(false));
  actions.append(yes, no);
  box.append(title, question, actions);
  $('#log').append(box);
  $('#log').scrollTop = $('#log').scrollHeight;
}

// A retry reuses the message id, so the backend runs the message once.
async function sendMessage(text, messageId) {
  const mine = sessionId;
  setBusy(true);
  const waiting = add('bot', 'Working on it…');
  const answer = await api('/chat', { session_id: mine, message: text, message_id: messageId });
  if (mine !== sessionId) return;
  waiting.remove();
  setBusy(false);
  if (answer.status === 401) return showLogin('Your session ended. Please verify again.');
  if (answer.status === 200) return showResult(answer.data);
  const note = add('sys', problem(answer) + ' ');
  const retry = document.createElement('button');
  retry.type = 'button';
  retry.className = 'ghost';
  retry.textContent = 'Retry';
  retry.addEventListener('click', () => {
    if (busy) return;
    note.remove();
    sendMessage(text, messageId);
  });
  note.append(retry);
}

$('#by').addEventListener('change', (event) => {
  $('#ident-label').textContent = event.target.value === 'phone' ? 'Phone number' : 'Full name';
  $('#ident').value = '';
});

$('#login').addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = $('#login-button');
  button.disabled = true;
  $('#login-error').hidden = true;
  const candidate = randomId();
  const body = { session_id: candidate, date_of_birth: $('#dob').value };
  body[$('#by').value] = $('#ident').value.trim();
  const answer = await api('/verify', body);
  button.disabled = false;
  if (answer.status === 200 && answer.data.verified === true) {
    sessionId = candidate;
    $('#login').reset();
    showChat();
    return;
  }
  $('#login-error').textContent = answer.status === 401
    ? 'We could not verify those details.'
    : problem(answer);
  $('#login-error').hidden = false;
});

$('#text').addEventListener('input', (event) => {
  $('#count').textContent = `${event.target.value.length} / 2000`;
});

$('#send').addEventListener('submit', (event) => {
  event.preventDefault();
  const text = $('#text').value.trim();
  if (!text || busy) return;
  add('me', text);
  $('#text').value = '';
  $('#count').textContent = '0 / 2000';
  sendMessage(text, randomId().slice(0, 32));
});

$('#end').addEventListener('click', async () => {
  if (busy || !window.confirm('End this chat?')) return;
  setBusy(true);
  await api('/end', { session_id: sessionId, outcome: $('#outcome').value });
  showLogin(''); // the session id is forgotten even if the server could not be told
});

// A page restored by the Back button must not show the previous customer's chat.
window.addEventListener('pageshow', (event) => { if (event.persisted) showLogin(''); });
