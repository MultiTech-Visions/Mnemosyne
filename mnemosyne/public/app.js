/**
 * Mnemosyne UI.
 *
 * Tasks, topics, thoughts and sales notes are instances of one pattern: a typed
 * list of items with an id, a timestamp, an optional enum severity, and
 * render/remove/clear operations. There is ONE ListPanel here, configured once
 * per list by the descriptors in LISTS — the old build copied all of this per
 * list (handoff §6).
 *
 * The role toggles are drawn from the list the server sends, so a role added in
 * roles.py shows up here without a change to this file.
 *
 * Every string that came from the model goes through textContent or a text node.
 * There is no innerHTML on model-supplied data and no hand-rolled escaper to get
 * wrong.
 */

const socketUrl = `ws://${location.host}/ws`;

/* ------------------------------------------------------------------ helpers */

const el = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
};

const formatTime = (epochSeconds) =>
  new Date(epochSeconds * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

/** Required field or bust — the client half of the no-silent-defaults rule. */
const requireField = (object, key, context) => {
  const value = object?.[key];
  if (value === undefined || value === null) {
    throw new Error(`${context}: missing required field "${key}"`);
  }
  return value;
};

/** "Who" and "Due" for anything that has an owner and a deadline. */
const ownedMeta = (item) => {
  if (item.data === null) return []; // captured before owner and deadline existed
  const bits = [];
  if (item.data.owner) bits.push(`Who: ${item.data.owner}`);
  if (item.data.deadline) bits.push(`Due: ${item.data.deadline}`);
  return bits;
};

/**
 * One row: time, severity badge, text, then meta and detail lines. Used by
 * every ListPanel and by the debrief, so a follow-up looks like a task because
 * it is drawn by the same code.
 *
 *   severityField  label for the badge's tooltip, or null for no badge
 *   meta           (item) => string[] shown under the text, or null
 */
function buildItemNode(item, { severityField, meta }) {
  const node = el('li', 'item');
  if (item.severity) node.dataset.severity = item.severity;

  if (item.created_at !== null) node.append(el('span', 'item-time', formatTime(item.created_at)));

  if (severityField && item.severity) {
    const badge = el('span', 'badge', item.severity.toUpperCase());
    badge.dataset.severity = item.severity;
    badge.title = `${severityField}: ${item.severity}`;
    node.append(badge);
  }

  const body = el('div', 'item-text');
  body.append(el('span', null, item.emoji ? `${item.emoji} ${item.text}` : item.text));
  if (meta) {
    const bits = meta(item);
    if (bits.length > 0) body.append(el('div', 'item-meta', bits.join('  ·  ')));
  }
  if (item.detail) body.append(el('div', 'item-detail', item.detail));
  node.append(body);
  return node;
}

/* -------------------------------------------------------------------- toast */

const toastNode = document.getElementById('toast');
let toastTimer = null;

function toast(message, tone = 'info') {
  toastNode.textContent = message;
  toastNode.dataset.tone = tone;
  toastNode.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toastNode.hidden = true; }, tone === 'error' ? 8000 : 4000);
}

/* ------------------------------------------------------------ confirm modal */

const confirmDialog = document.getElementById('confirm');
const confirmTitle = document.getElementById('confirm-title');
const confirmBody = document.getElementById('confirm-body');
const confirmOk = document.getElementById('confirm-ok');
const confirmCancel = document.getElementById('confirm-cancel');
let confirmResolve = null;

/** Every destructive or outbound action goes through here. */
function confirmAction({ title, body, okLabel = 'Confirm', danger = true }) {
  confirmTitle.textContent = title;
  confirmBody.textContent = body;
  confirmOk.textContent = okLabel;
  confirmOk.classList.toggle('danger', danger);
  confirmDialog.showModal();
  return new Promise((resolve) => { confirmResolve = resolve; });
}

const settleConfirm = (value) => {
  confirmDialog.close();
  if (confirmResolve) { confirmResolve(value); confirmResolve = null; }
};

confirmOk.addEventListener('click', () => settleConfirm(true));
confirmCancel.addEventListener('click', () => settleConfirm(false));
confirmDialog.addEventListener('cancel', (event) => { event.preventDefault(); settleConfirm(false); });

/* ------------------------------------------------------------------- socket */

class Bridge {
  constructor(url) {
    this.url = url;
    this.handlers = new Map();
    this.socket = null;
    this.attempt = 0;
  }

  on(type, handler) { this.handlers.set(type, handler); return this; }

  connect() {
    this.socket = new WebSocket(this.url);

    this.socket.addEventListener('open', () => {
      this.attempt = 0;
      setConnection('connected');
    });

    this.socket.addEventListener('message', (event) => {
      let message;
      try {
        message = JSON.parse(event.data);
      } catch {
        console.error('bridge sent non-JSON', event.data);
        return;
      }
      const handler = this.handlers.get(message.type);
      if (!handler) {
        console.warn('no handler for', message.type);
        return;
      }
      try {
        handler(message);
      } catch (error) {
        console.error('handler failed for', message.type, error);
        toast(String(error.message || error), 'error');
      }
    });

    this.socket.addEventListener('close', () => {
      if (stopped) return; // ended on purpose: there is nothing to reconnect to
      setConnection('reconnecting');
      const delay = Math.min(1000 * 2 ** this.attempt++, 15000);
      setTimeout(() => this.connect(), delay);
    });

    this.socket.addEventListener('error', () => this.socket.close());
  }

  send(message) {
    if (this.socket?.readyState !== WebSocket.OPEN) {
      toast('Not connected to the Mnemosyne process.', 'error');
      return false;
    }
    this.socket.send(JSON.stringify(message));
    return true;
  }
}

let stopped = false; // Stop was pressed and the server said goodbye

const bridge = new Bridge(socketUrl);

/* ------------------------------------------------------- the one list module */

/**
 * One list panel. Behaviour comes entirely from the descriptor, so tasks,
 * topics and thoughts share this code instead of copying it.
 *
 * descriptor:
 *   kind           server-side list kind ("task" | "topic" | "thought" | "advice")
 *   root           container element
 *   severityField  label for the severity badge, or null for no badge
 *   meta           (item) => string[] shown under the text, or null
 *   newestFirst    prepend instead of append
 *   limit          keep at most this many rendered items
 *   showRemove     per-item remove control
 *   confirmClear   text for the clear-all confirmation
 */
class ListPanel {
  constructor(descriptor) {
    Object.assign(this, descriptor);
    this.list = this.root?.querySelector('[data-items]');
    if (!this.list) {
      throw new Error(`ListPanel "${this.kind}": no [data-items] container in the markup`);
    }
    this.countNode = this.root.querySelector('[data-count]');
    this.emptyNode = this.root.querySelector('[data-empty]');
    this.items = [];

    this.root.querySelector('[data-action="clear"]')?.addEventListener('click', () => this.clear());
    this.root.querySelector('[data-action="export"]')?.addEventListener('click', () => this.export());
  }

  setItems(items) {
    this.items = this.newestFirst ? [...items].reverse() : [...items];
    if (this.limit) this.items = this.items.slice(0, this.limit);
    this.render();
  }

  add(item) {
    if (this.newestFirst) this.items.unshift(item); else this.items.push(item);
    if (this.limit && this.items.length > this.limit) {
      this.items = this.newestFirst ? this.items.slice(0, this.limit) : this.items.slice(-this.limit);
    }
    this.render();
  }

  remove(id) {
    this.items = this.items.filter((item) => item.id !== id);
    this.render();
  }

  render() {
    this.list.replaceChildren(...this.items.map((item, index) => this.renderItem(item, index)));
    if (this.countNode) this.countNode.textContent = String(this.items.length);
    if (this.emptyNode) this.emptyNode.hidden = this.items.length > 0;
    this.onRender?.(this.items);
  }

  /** `index` is the item's position as displayed; 0 is the top of the list. */
  renderItem(item, index) {
    const node = buildItemNode(item, this);

    if (this.showRemove) {
      const remove = el('button', 'remove', '×');
      remove.type = 'button';
      remove.title = 'Remove';
      remove.setAttribute('aria-label', `Remove: ${item.text}`);
      remove.addEventListener('click', () => this.removeItem(item));
      node.append(remove);
    }
    return node;
  }

  async removeItem(item) {
    const ok = await confirmAction({
      title: 'Remove this item?',
      body: item.text,
      okLabel: 'Remove',
    });
    if (ok) bridge.send({ type: 'remove_item', kind: this.kind, id: item.id });
  }

  async clear() {
    if (this.items.length === 0) { toast('Nothing to clear.'); return; }
    const ok = await confirmAction({
      title: this.confirmClear,
      body: `${this.items.length} item(s) will be permanently deleted.`,
      okLabel: 'Clear all',
    });
    if (ok) bridge.send({ type: 'clear_list', kind: this.kind });
  }

  async export() {
    const ok = await confirmAction({
      title: 'Write a summary?',
      body: sendEmailEnabled
        ? 'A summary file will be written and emailed to the configured address.'
        : 'A summary file will be written to the exports folder.',
      okLabel: sendEmailEnabled ? 'Write and send' : 'Write summary',
      danger: false,
    });
    if (ok) bridge.send({ type: 'export', kinds: [this.kind], send_email: sendEmailEnabled });
  }
}

/* -------------------------------------------------- the three configurations */

const thoughtPanel = document.getElementById('thought-panel');
let thoughtTimer = null;
let thoughtVisibleMs = 15000;

const advicePanel = document.getElementById('advice-panel');
let adviceTimer = null;
let adviceFreshMs = 45000;
let adviceHidden = false; // the user pressed Hide; the next note brings it back

const panels = {};

const LISTS = [
  {
    kind: 'task',
    root: document.querySelector('.panel[data-kind="task"]'),
    severityField: 'Priority',
    meta: ownedMeta,
    newestFirst: false,
    limit: null,
    showRemove: true,
    confirmClear: 'Clear every task?',
  },
  {
    kind: 'topic',
    root: document.querySelector('.panel[data-kind="topic"]'),
    severityField: 'Importance',
    meta: null,
    newestFirst: false,
    limit: null,
    showRemove: true,
    confirmClear: 'Clear every topic?',
  },
  {
    // Same module, different dials: newest first, five at a time, no badges,
    // no remove control, and the whole panel hides itself when it goes quiet.
    kind: 'thought',
    root: thoughtPanel,
    severityField: null,
    meta: null,
    newestFirst: true,
    limit: 5,
    showRemove: false,
    confirmClear: 'Clear the train of thought?',
    onRender(items) {
      if (items.length === 0) { thoughtPanel.hidden = true; return; }
      thoughtPanel.hidden = false;
      clearTimeout(thoughtTimer);
      thoughtTimer = setTimeout(() => { thoughtPanel.hidden = true; }, thoughtVisibleMs);
    },
  },
  {
    // The sales advisor. Newest note on top and drawn in full; the two before
    // it stay underneath, compact, in case you glanced away.
    kind: 'advice',
    root: advicePanel,
    severityField: null,
    meta: null,
    newestFirst: true,
    limit: 3,
    showRemove: false,
    confirmClear: 'Clear the sales notes?',
    onRender() { syncAdvicePanel(); },
  },
];

for (const descriptor of LISTS) panels[descriptor.kind] = new ListPanel(descriptor);

/**
 * Sales notes: what they said, what to say, and the points to hit. The top
 * note is the live one; older ones shrink to a single line.
 */
panels.advice.renderItem = function renderAdvice(item, index) {
  const data = requireField(item, 'data', 'sales note');
  const current = index === 0;
  const node = el('li', current ? 'advice-card current' : 'advice-card');

  const head = el('div', 'advice-head');
  head.append(el('span', 'advice-signal', requireField(data, 'signal', 'sales note').replaceAll('_', ' ')));
  head.append(el('span', 'item-time', formatTime(item.created_at)));
  node.append(head);

  if (current) {
    const heard = el('p', 'advice-heard');
    heard.append(el('span', 'advice-label', 'They said'), ` “${requireField(item, 'detail', 'sales note')}”`);
    node.append(heard);
  }

  const say = el('p', 'advice-say');
  if (current) say.append(el('span', 'advice-label', 'Say'));
  say.append(item.text);
  node.append(say);

  if (current) {
    const points = el('ul', 'advice-points');
    for (const point of requireField(data, 'key_points', 'sales note')) points.append(el('li', null, point));
    node.append(points);
  }
  return node;
};

/** Shown only while the role is on, there is a note, and it was not hidden. */
function syncAdvicePanel() {
  const roleOn = currentSettings.role_sales === true;
  advicePanel.hidden = !roleOn || adviceHidden || panels.advice.items.length === 0;
}

/** A note just arrived: bring the panel back and mark it live for a while. */
function flagAdviceFresh() {
  adviceHidden = false;
  advicePanel.dataset.fresh = 'true';
  clearTimeout(adviceTimer);
  adviceTimer = setTimeout(() => { advicePanel.dataset.fresh = 'false'; }, adviceFreshMs);
  syncAdvicePanel();
}

document.getElementById('advice-hide').addEventListener('click', () => {
  adviceHidden = true;
  syncAdvicePanel();
});

/* Thought items render a little differently; same module, overridden renderer. */
panels.thought.renderItem = function renderThought(item) {
  const node = el('li');
  node.append(el('span', 'thought-emoji', item.emoji || '💭'));
  const body = el('div');
  body.append(el('span', null, item.text));
  if (item.detail) body.append(el('div', 'thought-context', item.detail));
  node.append(body);
  return node;
};

/* -------------------------------------------------------------- emotion head */

const emotionRoot = document.getElementById('emotion');
const emotionNodes = {
  emoji: document.getElementById('emotion-emoji'),
  name: document.getElementById('emotion-name'),
  pct: document.getElementById('emotion-pct'),
  bar: document.getElementById('emotion-bar'),
  advice: document.getElementById('emotion-advice'),
};

function renderEmotion(emotion) {
  if (!emotion) return;
  const name = requireField(emotion, 'primary_emotion', 'emotion');
  const intensity = Number(requireField(emotion, 'intensity', 'emotion'));
  const pct = Math.round(Math.min(Math.max(intensity, 0), 1) * 100);

  emotionRoot.dataset.empty = 'false';
  emotionNodes.emoji.textContent = emotion.emoji || '😐';
  emotionNodes.name.textContent = name;
  emotionNodes.pct.textContent = `${pct}%`;
  emotionNodes.bar.style.width = `${pct}%`;
  // Colour bands at 40% and 70%.
  emotionNodes.bar.dataset.band = pct >= 70 ? 'high' : pct >= 40 ? 'mid' : 'low';
  emotionNodes.advice.textContent = emotion.advice || '';
}

/** Back to how the header looks before anything has been heard. */
function resetEmotion() {
  emotionRoot.dataset.empty = 'true';
  emotionNodes.emoji.textContent = '😐';
  emotionNodes.name.textContent = 'Listening';
  emotionNodes.pct.textContent = '';
  emotionNodes.bar.style.width = '0';
  delete emotionNodes.bar.dataset.band;
  emotionNodes.advice.textContent = 'Waiting for the conversation to start.';
}

/* -------------------------------------------------------------------- roles */

const rolesNode = document.getElementById('roles');
let roleList = []; // [{ key, setting, label, blurb }] from the server

function renderRoles(settings) {
  rolesNode.replaceChildren(...roleList.map((role) => {
    const on = requireField(settings, role.setting, 'settings');
    const chip = el('button', 'role-chip', role.label);
    chip.type = 'button';
    chip.title = role.blurb;
    chip.setAttribute('aria-pressed', String(on));
    chip.addEventListener('click', () => {
      bridge.send({ type: 'update_settings', settings: { [role.setting]: !on } });
    });
    return chip;
  }));
}

/* ------------------------------------------------------------------- status */

const connNode = document.getElementById('conn');
const statsNode = document.getElementById('stats');

function setConnection(state, detail) {
  connNode.dataset.state = state;
  // "fatal" is the wire name for running-but-deaf; say that in plain words.
  connNode.textContent = state === 'fatal' ? 'not listening' : state;
  connNode.title = detail || '';
}

const problemNode = document.getElementById('problem');

/**
 * Connection state, counters and the standing-problem banner, from one status
 * object — the one in the first message and every one after it.
 *
 * "fatal" means running but not listening. That gets a banner that stays put,
 * not a toast that is gone before anyone has read it.
 */
function applyStatus(status) {
  if (status.state) setConnection(status.state, status.detail);
  renderStats(status);
  const fatal = status.state === 'fatal';
  problemNode.textContent = fatal ? requireField(status, 'detail', 'fatal status') : '';
  problemNode.hidden = !fatal;
  if ((status.state === 'error' || status.state === 'warning') && status.detail) {
    // An API error is never left as a tooltip on a small pill.
    toast(status.detail, 'error');
  }
}

function renderStats(status) {
  const bits = [];
  if (status.model) bits.push(status.model);
  if (status.turns_heard !== undefined) bits.push(`${status.turns_heard} turns heard`);
  if (status.tool_calls !== undefined) bits.push(`${status.tool_calls} tool calls`);
  if (status.dropped_frames) bits.push(`${status.dropped_frames} frames dropped`);
  if (status.expires_in_s != null) bits.push(`session ${Math.floor(status.expires_in_s / 60)}m left`);
  statsNode.textContent = bits.join(' · ');
}

/* ----------------------------------------------------------------- settings */

const settingsDialog = document.getElementById('settings');
const settingsInputs = {
  model: document.getElementById('set-model'),
  vadType: document.getElementById('set-vad-type'),
  threshold: document.getElementById('set-threshold'),
  thresholdVal: document.getElementById('set-threshold-val'),
  silence: document.getElementById('set-silence'),
  silenceVal: document.getElementById('set-silence-val'),
  eagerness: document.getElementById('set-eagerness'),
  context: document.getElementById('set-context'),
  salesBriefing: document.getElementById('set-sales-briefing'),
  summaryModel: document.getElementById('set-summary-model'),
  apiKey: document.getElementById('set-api-key'),
  apiKeyState: document.getElementById('api-key-state'),
  serverFields: document.getElementById('server-vad-fields'),
  semanticFields: document.getElementById('semantic-vad-fields'),
};

let currentSettings = {};
let sendEmailEnabled = false;

function syncVadFields() {
  const semantic = settingsInputs.vadType.value === 'semantic_vad';
  settingsInputs.serverFields.hidden = semantic;
  settingsInputs.semanticFields.hidden = !semantic;
}

function renderSettings(settings, apiKeySet) {
  currentSettings = settings;
  settingsInputs.model.value = settings.model;
  settingsInputs.vadType.value = settings.vad_type;
  settingsInputs.threshold.value = settings.vad_threshold;
  settingsInputs.thresholdVal.textContent = Number(settings.vad_threshold).toFixed(2);
  settingsInputs.silence.value = settings.vad_silence_ms;
  settingsInputs.silenceVal.textContent = `${settings.vad_silence_ms} ms`;
  settingsInputs.eagerness.value = settings.vad_eagerness;
  settingsInputs.context.value = settings.session_context;
  settingsInputs.salesBriefing.value = requireField(settings, 'sales_briefing', 'settings');
  settingsInputs.summaryModel.value = requireField(settings, 'summary_model', 'settings');
  thoughtVisibleMs = requireField(settings, 'thought_visible_ms', 'settings');
  adviceFreshMs = requireField(settings, 'advice_fresh_ms', 'settings');
  renderRoles(settings);
  syncAdvicePanel();
  if (apiKeySet !== undefined) {
    settingsInputs.apiKeyState.textContent = apiKeySet
      ? 'A key is stored in .env on this machine. It never reaches the browser.'
      : 'No key set. Mnemosyne cannot listen until you provide one.';
  }
  syncVadFields();
}

settingsInputs.threshold.addEventListener('input', (event) => {
  settingsInputs.thresholdVal.textContent = Number(event.target.value).toFixed(2);
});
settingsInputs.silence.addEventListener('input', (event) => {
  settingsInputs.silenceVal.textContent = `${event.target.value} ms`;
});
settingsInputs.vadType.addEventListener('change', syncVadFields);

document.getElementById('open-settings').addEventListener('click', () => settingsDialog.showModal());
document.getElementById('settings-cancel').addEventListener('click', () => {
  renderSettings(currentSettings);
  settingsInputs.apiKey.value = '';
  settingsDialog.close();
});

document.getElementById('settings-save').addEventListener('click', () => {
  const settings = {
    model: settingsInputs.model.value,
    vad_type: settingsInputs.vadType.value,
    vad_threshold: Number(settingsInputs.threshold.value),
    vad_silence_ms: Number(settingsInputs.silence.value),
    vad_eagerness: settingsInputs.eagerness.value,
    session_context: settingsInputs.context.value,
    sales_briefing: settingsInputs.salesBriefing.value,
    summary_model: settingsInputs.summaryModel.value,
  };
  const key = settingsInputs.apiKey.value.trim();
  if (key) settings.openai_api_key = key;
  if (bridge.send({ type: 'update_settings', settings })) {
    settingsInputs.apiKey.value = '';
    settingsDialog.close();
  }
});

settingsDialog.addEventListener('cancel', () => {
  renderSettings(currentSettings);
  settingsInputs.apiKey.value = '';
});

/* ---------------------------------------------------------- combined export */

document.getElementById('export-combined').addEventListener('click', async () => {
  const ok = await confirmAction({
    title: 'Write a raw export?',
    body: sendEmailEnabled
      ? 'Everything captured will be written to one file, as captured, and emailed. No AI summary.'
      : 'Everything captured will be written to one file in the exports folder, as captured. No AI summary.',
    okLabel: sendEmailEnabled ? 'Write and send' : 'Write export',
    danger: false,
  });
  if (ok) {
    bridge.send({
      type: 'export',
      kinds: ['task', 'topic', 'advice', 'thought'],
      send_email: sendEmailEnabled,
    });
  }
});

/* ------------------------------------------------------------------ debrief */

const debriefButton = document.getElementById('debrief');
const debriefDialog = document.getElementById('debrief-dialog');
const debriefNodes = {
  headline: document.getElementById('debrief-headline'),
  body: document.getElementById('debrief-body'),
  path: document.getElementById('debrief-path'),
};

function setDebriefBusy(busy) {
  debriefButton.disabled = busy;
  debriefButton.textContent = busy ? 'Writing the debrief…' : 'Debrief this call';
}

debriefButton.addEventListener('click', async () => {
  const ok = await confirmAction({
    title: 'Write the debrief?',
    body: `The transcript and everything captured go to OpenAI in one request and come back as a rundown plus the follow-ups: who each goes to, how important it is, and any deadline. ${
      sendEmailEnabled
        ? 'It is shown here, saved to the exports folder and emailed.'
        : 'It is shown here and saved to the exports folder.'}`,
    okLabel: 'Write debrief',
    danger: false,
  });
  if (ok) bridge.send({ type: 'debrief', send_email: sendEmailEnabled });
});

document.getElementById('debrief-close').addEventListener('click', () => debriefDialog.close());

function showDebrief(message) {
  const debrief = requireField(message, 'debrief', 'debrief_ready');
  const followUps = requireField(debrief, 'follow_ups', 'debrief');
  const keyPoints = requireField(debrief, 'key_points', 'debrief');

  debriefNodes.headline.textContent = requireField(debrief, 'headline', 'debrief');

  const nodes = [el('p', 'debrief-rundown', requireField(debrief, 'rundown', 'debrief'))];

  if (keyPoints.length > 0) {
    const points = el('ul', 'debrief-points');
    for (const point of keyPoints) points.append(el('li', null, point));
    nodes.push(points);
  }

  nodes.push(el('h4', null, `Follow-ups and action items (${followUps.length})`));
  if (followUps.length === 0) {
    nodes.push(el('p', 'empty', 'Nothing needs following up.'));
  } else {
    const list = el('ul', 'items');
    for (const entry of followUps) {
      // Same shape as a task, so it goes through the same row builder.
      list.append(buildItemNode({
        created_at: null,
        text: requireField(entry, 'action', 'follow-up'),
        detail: entry.why,
        severity: requireField(entry, 'importance', 'follow-up'),
        emoji: null,
        data: { owner: requireField(entry, 'owner', 'follow-up'), deadline: entry.deadline },
      }, { severityField: 'Importance', meta: ownedMeta }));
    }
    nodes.push(list);
  }

  debriefNodes.body.replaceChildren(...nodes);
  debriefNodes.path.textContent = message.sent_to
    ? `Saved to ${message.path} and sent to ${message.sent_to}.`
    : `Saved to ${message.path}`;
  debriefDialog.showModal();
}

/* -------------------------------------------------------------- new session */

document.getElementById('new-session').addEventListener('click', async () => {
  const ok = await confirmAction({
    title: 'Start a new session?',
    body: 'Every task, topic, sales note and the transcript from this call will be permanently deleted, and the listener starts fresh. Write the debrief first if you want one.',
    okLabel: 'Start new session',
  });
  if (ok) bridge.send({ type: 'new_session' });
});

/* --------------------------------------------------------------------- stop */

const stoppedNode = document.getElementById('stopped');
let pingTimer = null;

document.getElementById('stop').addEventListener('click', async () => {
  const ok = await confirmAction({
    title: 'Stop Mnemosyne?',
    body: `Listening ends, this page closes and the program shuts down. Everything captured so far is kept.${
      debriefButton.disabled ? ' The debrief being written right now will be lost.' : ''}`,
    okLabel: 'Stop',
  });
  if (ok) bridge.send({ type: 'stop' });
});

/**
 * The server has said it is shutting down. Close the page; where the browser
 * refuses, leave a screen that says so instead of a dead page that keeps
 * trying to reconnect.
 */
function showStopped() {
  stopped = true;
  clearInterval(pingTimer);
  // Open dialogs sit above everything, the stopped screen included.
  for (const dialog of document.querySelectorAll('dialog[open]')) dialog.close();
  stoppedNode.hidden = false;
  document.title = 'Mnemosyne — stopped';
  // A page may close its own tab only when the tab has shown nothing else,
  // which is how Start opens it. In any other tab this does nothing.
  window.close();
}

/* --------------------------------------------------------- message handlers */

bridge
  .on('hydrate', (message) => {
    const items = requireField(message, 'items', 'hydrate');
    roleList = requireField(message, 'roles', 'hydrate');
    // Settings first: the panels read them when they render.
    renderSettings(requireField(message, 'settings', 'hydrate'), message.api_key_set);
    for (const kind of Object.keys(panels)) panels[kind].setItems(requireField(items, kind, 'hydrate.items'));
    if (message.emotion === null) resetEmotion(); else renderEmotion(message.emotion);
    applyStatus(requireField(message, 'status', 'hydrate'));
    sendEmailEnabled = Boolean(message.smtp_configured);
    setDebriefBusy(requireField(message, 'debrief_running', 'hydrate'));
    // The panel starts hidden; hydration should not pop it open on load.
    if (items.thought.length > 0) thoughtPanel.hidden = true;
  })
  .on('item_added', (message) => {
    const panel = panels[requireField(message, 'kind', 'item_added')];
    if (!panel) throw new Error(`no panel for kind "${message.kind}"`);
    panel.add(requireField(message, 'item', 'item_added'));
    if (message.kind === 'advice') flagAdviceFresh();
  })
  .on('item_removed', (message) => {
    panels[message.kind]?.remove(message.id);
  })
  .on('list_cleared', (message) => {
    panels[message.kind]?.setItems([]);
  })
  .on('emotion', (message) => renderEmotion(message.emotion))
  .on('settings', (message) => {
    const settings = requireField(message, 'settings', 'settings');
    // Say which role flipped when that is what changed; "saved" otherwise.
    const flipped = roleList.filter((role) => currentSettings[role.setting] !== settings[role.setting]);
    renderSettings(settings, message.api_key_set);
    toast(flipped.length > 0
      ? flipped.map((role) => `${role.label} ${settings[role.setting] ? 'on' : 'off'}`).join(' · ')
      : 'Settings saved.');
  })
  .on('waiting', () => { /* the model explicitly chose to do nothing */ })
  .on('status', applyStatus)
  .on('stopped', showStopped)
  .on('debrief_started', () => setDebriefBusy(true))
  .on('debrief_ready', (message) => {
    setDebriefBusy(false);
    showDebrief(message);
  })
  .on('debrief_failed', (message) => {
    setDebriefBusy(false);
    toast(requireField(message, 'message', 'debrief_failed'), 'error');
  })
  .on('session_reset', () => {
    for (const kind of Object.keys(panels)) panels[kind].setItems([]);
    resetEmotion();
    toast('New session started.');
  })
  .on('export_ready', (message) => {
    toast(message.sent_to
      ? `Summary written to ${message.path} and sent to ${message.sent_to}.`
      : `Summary written to ${message.path}`);
  })
  .on('error', (message) => toast(message.message, 'error'));

bridge.connect();
pingTimer = setInterval(() => bridge.send({ type: 'ping' }), 5000);
