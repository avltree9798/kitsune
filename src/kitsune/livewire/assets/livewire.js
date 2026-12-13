/* Kitsune Livewire runtime: turns wire:* attributes into signed update requests and morphs the HTML that comes back. */
(function () {
  'use strict';
  if (window.Livewire && window.Livewire.started) { return; }

  var script = document.currentScript || document.querySelector('script[data-uri]');
  var config = { uri: script ? script.dataset.uri : '/livewire/update', upload: script ? script.dataset.upload : '/livewire/upload-file', csrf: script ? script.dataset.csrf : '' };
  var components = new Map();
  var listeners = {};
  var pollers = new Map();

  // ---------------------------------------------------------------- helpers
  function attr(el, name) { return el.getAttribute(name); }
  function rootOf(el) { return el.closest ? el.closest('[wire\\:id]') : null; }
  function get(object, path) { return path.split('.').reduce(function (o, k) { return o == null ? undefined : o[k]; }, object); }
  function set(object, path, value) {
    var keys = path.split('.'); var last = keys.pop(); var target = object;
    keys.forEach(function (k) { if (target[k] == null || typeof target[k] !== 'object') { target[k] = {}; } target = target[k]; });
    target[last] = value;
  }
  function directives(el) {
    var out = [];
    for (var i = 0; i < el.attributes.length; i++) {
      var name = el.attributes[i].name;
      if (name.indexOf('wire:') === 0) {
        var parts = name.slice(5).split('.');
        out.push({ name: parts[0], modifiers: parts.slice(1), value: el.attributes[i].value, attr: name });
      }
    }
    return out;
  }
  function withDirective(root, name) {
    var prefix = 'wire:' + name;
    return Array.prototype.filter.call(root.querySelectorAll('*'), function (el) {
      for (var i = 0; i < el.attributes.length; i++) { var n = el.attributes[i].name; if (n === prefix || n.indexOf(prefix + '.') === 0) { return true; } }
      return false;
    });
  }
  function hasModifier(d, m) { return d.modifiers.indexOf(m) !== -1; }
  function duration(d, fallback) {
    var index = d.modifiers.indexOf('debounce');
    if (index === -1) { return fallback; }
    var next = d.modifiers[index + 1];
    var match = next && /^(\d+)(ms|s)?$/.exec(next);
    return match ? parseInt(match[1], 10) * (match[2] === 's' ? 1000 : 1) : 250;
  }

  // ---------------------------------------------------------------- components
  function Component(el) {
    this.el = el;
    this.id = attr(el, 'wire:id');
    this.snapshot = JSON.parse(attr(el, 'wire:snapshot'));
    this.data = JSON.parse(JSON.stringify(this.snapshot.data));         // a working copy: the snapshot itself must stay exactly as the server signed it
    this.pending = { updates: {}, calls: [] };
    this.inflight = false;
    this.timer = null;
    this.loadingTargets = [];
  }
  Component.prototype.send = function () {
    var self = this;
    if (this.inflight) { return this.queued || (this.queued = new Promise(function (resolve) { self.afterFlight = resolve; })); }
    var batch = this.pending;
    this.pending = { updates: {}, calls: [] };
    if (!Object.keys(batch.updates).length && !batch.calls.length) { return Promise.resolve(); }
    this.inflight = true;
    this.setLoading(true, batch);
    return fetch(config.uri, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json', 'X-CSRF-TOKEN': config.csrf, 'X-Livewire': 'true' },
      credentials: 'same-origin',
      body: JSON.stringify({ components: [{ snapshot: JSON.stringify(this.snapshot), updates: batch.updates, calls: batch.calls }] })
    }).then(function (response) {
      if (!response.ok) { return response.text().then(function (text) { throw new Error('Livewire update failed (' + response.status + '): ' + text.slice(0, 300)); }); }
      return response.json();
    }).then(function (payload) {
      var result = payload.components[0];
      self.snapshot = JSON.parse(result.snapshot);
      self.data = JSON.parse(JSON.stringify(self.snapshot.data));
      self.applyEffects(result.effects || {});
    }).catch(function (error) {
      document.dispatchEvent(new CustomEvent('livewire:error', { detail: { component: self, error: error } }));
      console.error(error);
    }).then(function () {
      self.inflight = false;
      self.setLoading(false, batch);
      var queued = self.afterFlight; self.queued = null; self.afterFlight = null;
      if (Object.keys(self.pending.updates).length || self.pending.calls.length) { return self.send().then(function () { if (queued) { queued(); } }); }
      if (queued) { queued(); }
    });
  };
  Component.prototype.schedule = function (delay) {
    var self = this;
    clearTimeout(this.timer);
    if (!delay) { this.send(); return; }
    this.timer = setTimeout(function () { self.send(); }, delay);
  };
  Component.prototype.call = function (method, params) { this.pending.calls.push({ method: method, params: params || [] }); this.schedule(0); };
  Component.prototype.update = function (property, value, immediate, delay) {
    set(this.data, property, value);
    this.pending.updates[property] = value;
    if (immediate) { this.schedule(delay || 0); }
  };
  Component.prototype.applyEffects = function (effects) {
    if (effects.redirect) { window.location.href = effects.redirect; return; }
    if (effects.html) { morphRoot(this.el, effects.html, this); }
    (effects.dispatches || []).forEach(function (event) { dispatch(event.name, event.params || {}, event.to); });
    (effects.xjs || []).forEach(function (code) { (new Function('component', code))(this); }, this);
    syncModels(this);
  };
  Component.prototype.setLoading = function (on, batch) {
    var names = batch.calls.map(function (c) { return c.method.replace(/\(.*$/, ''); }).concat(Object.keys(batch.updates));
    this.active = (this.active || []).filter(function (b) { return b !== batch; });
    if (on) { this.active.push(batch); batch.names = names; }
    var self = this;
    var running = this.active;
    withDirective(this.el, 'loading').forEach(function (el) {
      if (rootOf(el) !== self.el) { return; }
      var d = directives(el).filter(function (x) { return x.name === 'loading'; })[0];
      var target = attr(el, 'wire:target');
      var wanted = target ? target.split(',').map(function (t) { return t.trim().replace(/\(.*$/, ''); }) : null;
      var busy = running.some(function (b) { return !wanted || b.names.some(function (n) { return wanted.indexOf(n) !== -1; }); });
      if (hasModifier(d, 'class')) { d.value.split(/\s+/).filter(Boolean).forEach(function (c) { el.classList.toggle(c, busy); }); }
      else if (hasModifier(d, 'attr')) { if (busy) { el.setAttribute(d.value, ''); } else { el.removeAttribute(d.value); } }
      else if (hasModifier(d, 'remove')) { el.style.display = busy ? 'none' : ''; }
      else { el.style.display = busy ? (d.modifiers.filter(function (m) { return ['block', 'flex', 'grid', 'inline', 'inline-block', 'inline-flex', 'table'].indexOf(m) !== -1; })[0] || 'inline-block') : 'none'; }
    });
    this.el.toggleAttribute('wire:loading-state', running.length > 0);
  };

  // ---------------------------------------------------------------- model binding
  function modelDirective(el) { return directives(el).filter(function (d) { return d.name === 'model'; })[0]; }
  function readValue(el, d) {
    var value;
    if (el.type === 'checkbox') {
      var root = rootOf(el);
      var same = Array.prototype.filter.call(root.querySelectorAll('input[type=checkbox]'), function (c) { var m = modelDirective(c); return m && m.value === d.value && rootOf(c) === root; });
      if (same.length > 1 || hasModifier(d, 'array')) { value = same.filter(function (c) { return c.checked; }).map(function (c) { return c.value; }); }
      else { value = el.checked; }
    } else if (el.type === 'radio') { value = el.value; }
    else if (el.tagName === 'SELECT' && el.multiple) { value = Array.prototype.filter.call(el.options, function (o) { return o.selected; }).map(function (o) { return o.value; }); }
    else if (el.type === 'file') { value = null; }
    else { value = el.value; }
    if (hasModifier(d, 'number') && typeof value === 'string' && value !== '') { var n = Number(value); if (!isNaN(n)) { value = n; } }
    return value;
  }
  function syncModels(component) {
    withDirective(component.el, 'model').forEach(function (el) { syncModel(component, el); });
  }
  function syncModel(component, el) {
    if (rootOf(el) !== component.el) { return; }
    var d = modelDirective(el);
    if (!d) { return; }
    var value = get(component.data, d.value);
    if (el.type === 'file') { return; }
    if (document.activeElement === el && !(el.type === 'checkbox' || el.type === 'radio')) { return; }
    if (el.type === 'checkbox') {
      el.checked = Array.isArray(value) ? value.indexOf(el.value) !== -1 : !!value;
    } else if (el.type === 'radio') { el.checked = String(value) === el.value; }
    else if (el.tagName === 'SELECT' && el.multiple) { Array.prototype.forEach.call(el.options, function (o) { o.selected = Array.isArray(value) && value.indexOf(o.value) !== -1; }); }
    else { var text = value == null ? '' : String(value); if (el.value !== text) { el.value = text; } }
  }

  function handleModel(event) {
    var el = event.target;
    var d = el.getAttribute && modelDirective(el);
    if (!d) { return; }
    var component = components.get(attr(rootOf(el), 'wire:id'));
    if (!component) { return; }
    var live = hasModifier(d, 'live');
    var blur = hasModifier(d, 'blur') || hasModifier(d, 'lazy');
    var type = event.type;
    if (el.type === 'file') {
      if (type !== 'change') { return; }
      upload(component, d.value, el);
      return;
    }
    var immediate = (type === 'input' && live) || (type === 'change' && (live || blur || el.type === 'checkbox' || el.type === 'radio' || el.tagName === 'SELECT')) || (type === 'focusout' && blur);
    if (type === 'focusout' && !blur) { return; }
    if (type === 'input' && blur) { return; }
    component.update(d.value, readValue(el, d), immediate, immediate && type === 'input' ? duration(d, 150) : 0);
  }

  function upload(component, property, input) {
    var form = new FormData();
    Array.prototype.forEach.call(input.files, function (file) { form.append('files[]', file); });
    if (!input.files.length) { component.update(property, input.multiple ? [] : null, true); return; }
    component.el.dispatchEvent(new CustomEvent('livewire-upload-start', { bubbles: true }));
    fetch(config.upload, { method: 'POST', headers: { 'X-CSRF-TOKEN': config.csrf, 'Accept': 'application/json' }, credentials: 'same-origin', body: form })
      .then(function (response) { if (!response.ok) { throw new Error('Upload failed (' + response.status + ')'); } return response.json(); })
      .then(function (payload) {
        component.update(property, input.multiple ? payload.paths : payload.paths[0], true);
        component.el.dispatchEvent(new CustomEvent('livewire-upload-finish', { bubbles: true }));
      }).catch(function (error) { component.el.dispatchEvent(new CustomEvent('livewire-upload-error', { bubbles: true, detail: error })); });
  }

  // ---------------------------------------------------------------- actions
  function parseCall(expression) {
    var match = /^\s*([$\w.]+)\s*(?:\(([\s\S]*)\))?\s*$/.exec(expression);
    if (!match) { throw new Error('Cannot read the wire action [' + expression + ']'); }
    var params = [];
    if (match[2] && match[2].trim()) { params = (new Function('return [' + match[2] + ']'))(); }
    return { method: match[1], params: params };
  }
  function run(component, expression, event) {
    var call = parseCall(expression);
    if (call.method === '$dispatch') { dispatch(call.params[0], call.params[1] || {}); return; }
    if (call.method === '$event') { return; }
    component.pending.calls.push(call);
    component.schedule(0);
  }
  function handleEvent(event) {
    var el = event.target;
    if (!el.closest) { return; }
    var type = event.type;
    for (var node = el; node && node !== document; node = node.parentElement) {
      if (!node.attributes) { continue; }
      var root = rootOf(node);
      if (!root) { return; }
      var component = components.get(attr(root, 'wire:id'));
      if (!component) { continue; }
      var handled = directives(node).filter(function (d) {
        if (d.name === type || (d.name === 'keydown' && type === 'keydown') || (d.name === 'keyup' && type === 'keyup')) { return true; }
        return false;
      });
      for (var i = 0; i < handled.length; i++) {
        var d = handled[i];
        if ((d.name === 'keydown' || d.name === 'keyup') && d.modifiers.length) {
          var key = d.modifiers.filter(function (m) { return m !== 'prevent' && m !== 'stop'; })[0];
          if (key && key.toLowerCase() !== event.key.toLowerCase() && !(key === 'space' && event.key === ' ')) { continue; }
        }
        if (d.name === 'submit' || hasModifier(d, 'prevent')) { event.preventDefault(); }
        if (hasModifier(d, 'stop')) { event.stopPropagation(); }
        if (hasModifier(d, 'self') && event.target !== node) { continue; }
        if (node.hasAttribute('wire:confirm') && !window.confirm(attr(node, 'wire:confirm'))) { event.preventDefault(); continue; }
        run(component, d.value, event);
      }
    }
  }

  // ---------------------------------------------------------------- events between components
  function dispatch(name, params, to) {
    document.dispatchEvent(new CustomEvent(name, { detail: params, bubbles: true }));
    (listeners[name] || []).forEach(function (fn) { fn(params); });
    components.forEach(function (component) {
      if (to && component.snapshot.memo.name !== to) { return; }
      var method = (component.snapshot.memo.listeners || {})[name];
      if (method) { component.call(method, Object.keys(params || {}).map(function (k) { return params[k]; })); }
    });
  }

  // ---------------------------------------------------------------- morphing
  function keyOf(node) { return node.nodeType === 1 ? (attr(node, 'wire:key') || attr(node, 'wire:id') || node.id || null) : null; }
  function morphRoot(el, html, component) {
    var template = document.createElement('template');
    template.innerHTML = html.trim();
    var next = template.content.firstElementChild;
    if (!next) { return; }
    morphElement(el, next);
  }
  function morphElement(from, to) {
    if (from.hasAttribute('wire:ignore')) { return; }
    if (to.hasAttribute('wire:stub')) { return; }
    if (from.tagName !== to.tagName) { from.replaceWith(to); return; }
    var i;
    for (i = from.attributes.length - 1; i >= 0; i--) {
      var name = from.attributes[i].name;
      if (!to.hasAttribute(name) && name !== 'wire:loading-state' && !(name === 'style' && from.hasAttribute('wire:loading'))) { from.removeAttribute(name); }
    }
    for (i = 0; i < to.attributes.length; i++) {
      var a = to.attributes[i];
      if (a.name === 'style' && from.hasAttribute('wire:loading')) { continue; }
      if (from.getAttribute(a.name) !== a.value) { from.setAttribute(a.name, a.value); }
    }
    if (from.tagName === 'INPUT' || from.tagName === 'TEXTAREA' || from.tagName === 'SELECT') {
      if (document.activeElement !== from && !modelDirective(from)) {
        if (from.type === 'checkbox' || from.type === 'radio') { from.checked = to.checked; } else if (from.value !== to.value && to.hasAttribute('value')) { from.value = to.value; }
      }
      if (from.tagName === 'TEXTAREA' && !modelDirective(from) && document.activeElement !== from) { from.value = to.value; }
      if (from.tagName === 'SELECT') { return morphChildren(from, to); }
      return;
    }
    morphChildren(from, to);
  }
  function morphChildren(from, to) {
    var existing = {};
    Array.prototype.forEach.call(from.childNodes, function (n) { var k = keyOf(n); if (k) { existing[k] = n; } });
    var cursor = from.firstChild;
    Array.prototype.slice.call(to.childNodes).forEach(function (wanted) {
      var key = keyOf(wanted);
      var match = null;
      if (key && existing[key]) { match = existing[key]; delete existing[key]; }
      else if (!key && cursor && !keyOf(cursor) && cursor.nodeType === wanted.nodeType && (cursor.nodeType !== 1 || cursor.tagName === wanted.tagName)) { match = cursor; }
      if (match) {
        if (match !== cursor) { from.insertBefore(match, cursor); } else { cursor = cursor.nextSibling; }
        if (match.nodeType === 1) { morphElement(match, wanted); } else if (match.nodeValue !== wanted.nodeValue) { match.nodeValue = wanted.nodeValue; }
      } else {
        from.insertBefore(wanted, cursor);
      }
    });
    while (cursor) { var next = cursor.nextSibling; from.removeChild(cursor); cursor = next; }
    Object.keys(existing).forEach(function (k) { if (existing[k].parentNode === from) { from.removeChild(existing[k]); } });
  }

  // ---------------------------------------------------------------- boot
  function initialise(el) {
    var id = attr(el, 'wire:id');
    if (!id || components.has(id) || !el.hasAttribute('wire:snapshot')) { return; }
    var component = new Component(el);
    components.set(id, component);
    syncModels(component);
    if (el.hasAttribute('wire:lazy')) { component.call('__lazy'); }
    directives(el).forEach(function (d) { if (d.name === 'init') { run(component, d.value); } });
    el.querySelectorAll('[wire\\:init]').forEach(function (child) { if (rootOf(child) === el && !child.__initDone) { child.__initDone = true; run(component, attr(child, 'wire:init')); } });
  }
  function startPolling() {
    withDirective(document, 'poll').forEach(function (el) {
      if (pollers.has(el)) { return; }
      var d = directives(el).filter(function (x) { return x.name === 'poll'; })[0];
      var ms = 2000;
      d.modifiers.forEach(function (m) { var match = /^(\d+)(ms|s)?$/.exec(m); if (match) { ms = parseInt(match[1], 10) * (match[2] === 's' ? 1000 : 1); } });
      var timer = setInterval(function () {
        if (!document.body.contains(el)) { clearInterval(timer); pollers.delete(el); return; }
        var component = components.get(attr(rootOf(el), 'wire:id'));
        if (component) { run(component, d.value || '$refresh'); }
      }, ms);
      pollers.set(el, timer);
    });
  }
  function scan(root) {
    (root || document).querySelectorAll('[wire\\:id]').forEach(initialise);
    startPolling();
  }
  function start() {
    ['click', 'submit', 'keydown', 'keyup', 'change', 'focusin', 'focusout', 'mouseenter', 'mouseover'].forEach(function (type) {
      document.addEventListener(type, handleEvent, true);
    });
    ['input', 'change', 'focusout'].forEach(function (type) { document.addEventListener(type, handleModel, true); });
    scan(document);
    new MutationObserver(function () { scan(document); }).observe(document.body, { childList: true, subtree: true });
    document.dispatchEvent(new CustomEvent('livewire:init'));
  }

  window.Livewire = {
    started: true,
    start: start,
    find: function (id) { return components.get(id); },
    all: function () { return Array.from(components.values()); },
    dispatch: dispatch,
    on: function (name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
    config: config
  };
  if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', start); } else { start(); }
})();
