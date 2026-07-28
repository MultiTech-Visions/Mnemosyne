/**
 * Mnemosyne UI.
 *
 * Tasks, topics and thoughts are three instances of one pattern: a typed list of
 * items with an id, a timestamp, an optional enum severity, and
 * render/remove/clear operations. There is ONE ListPanel here, configured three
 * times by the descriptors in LISTS — the old build triplicated all of this
 * (handoff §6).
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

const bridge = new Bridge(socketUrl);

/* ------------------------------------------------------- the one list module */

/**
 * One list panel. Behaviour comes entirely from the descriptor, so tasks,
 * topics and thoughts share this code instead of copying it.
 *
 * descriptor:
 *   kind           server-side list kind ("task" | "topic" | "thought")
 *   root           container element
 *   severityField  label for the severity badge, or null for no badge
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
    this.list.replaceChildren(...this.items.map((item) => this.renderItem(item)));
    if (this.countNode) this.countNode.textContent = String(this.items.length);
    if (this.emptyNode) this.emptyNode.hidden = this.items.length > 0;
    this.onRender?.(this.items);
  }

  renderItem(item) {
    const node = el('li', 'item');
    if (item.severity) node.dataset.severity = item.severity;

    node.append(el('span', 'item-time', formatTime(item.created_at)));

    if (this.severityField && item.severity) {
      const badge = el('span', 'badge', item.severity.toUpperCase());
      badge.dataset.severity = item.severity;
      badge.title = `${this.severityField}: ${item.severity}`;
      node.append(badge);
    }

    const body = el('div', 'item-text');
    const line = el('span', null, item.emoji ? `${item.emoji} ${item.text}` : item.text);
    body.append(line);
    if (item.detail) body.append(el('div', 'item-detail', item.detail));
    node.append(body);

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

const panels = {};

const LISTS = [
  {
    kind: 'task',
    root: document.querySelector('.panel[data-kind="task"]'),
    severityField: 'Priority',
    newestFirst: false,
    limit: null,
    showRemove: true,
    confirmClear: 'Clear every task?',
  },
  {
    kind: 'topic',
    root: document.querySelector('.panel[data-kind="topic"]'),
    severityField: 'Importance',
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
];

for (const descriptor of LISTS) panels[descriptor.kind] = new ListPanel(descriptor);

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

/* ------------------------------------------------------------------- status */

const connNode = document.getElementById('conn');
const statsNode = document.getElementById('stats');

function setConnection(state, detail) {
  connNode.dataset.state = state;
  connNode.textContent = state;
  connNode.title = detail || '';
}

function renderStats(status) {
  if (!status) return;
  const bits = [];
  if (status.model) bits.push(status.model);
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
  settingsInputs.context.value = settings.session_context || '';
  thoughtVisibleMs = settings.thought_visible_ms ?? 15000;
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
    title: 'Write a combined summary?',
    body: sendEmailEnabled
      ? 'Tasks, topics and the train of thought will be written to one file and emailed.'
      : 'Tasks, topics and the train of thought will be written to one file in the exports folder.',
    okLabel: sendEmailEnabled ? 'Write and send' : 'Write summary',
    danger: false,
  });
  if (ok) {
    bridge.send({ type: 'export', kinds: ['task', 'topic', 'thought'], send_email: sendEmailEnabled });
  }
});

/* --------------------------------------------------------- message handlers */

bridge
  .on('hydrate', (message) => {
    const items = message.items || {};
    for (const kind of Object.keys(panels)) panels[kind].setItems(items[kind] || []);
    renderEmotion(message.emotion);
    renderSettings(message.settings, message.api_key_set);
    renderStats(message.status);
    sendEmailEnabled = Boolean(message.smtp_configured);
    // The panel starts hidden; hydration should not pop it open on load.
    if (message.items?.thought?.length) thoughtPanel.hidden = true;
  })
  .on('item_added', (message) => {
    const panel = panels[requireField(message, 'kind', 'item_added')];
    if (!panel) throw new Error(`no panel for kind "${message.kind}"`);
    panel.add(requireField(message, 'item', 'item_added'));
  })
  .on('item_removed', (message) => {
    panels[message.kind]?.remove(message.id);
  })
  .on('list_cleared', (message) => {
    panels[message.kind]?.setItems([]);
  })
  .on('emotion', (message) => renderEmotion(message.emotion))
  .on('settings', (message) => {
    renderSettings(message.settings, message.api_key_set);
    toast('Settings saved.');
  })
  .on('waiting', () => { /* the model explicitly chose to do nothing */ })
  .on('status', (message) => {
    if (message.state) setConnection(message.state, message.detail);
    renderStats(message);
    if (message.state === 'fatal') {
      toast(message.detail || 'The listening session stopped.', 'error');
    }
  })
  .on('export_ready', (message) => {
    toast(message.sent_to
      ? `Summary written to ${message.path} and sent to ${message.sent_to}.`
      : `Summary written to ${message.path}`);
  })
  .on('error', (message) => toast(message.message, 'error'));

bridge.connect();
setInterval(() => bridge.send({ type: 'ping' }), 5000);
