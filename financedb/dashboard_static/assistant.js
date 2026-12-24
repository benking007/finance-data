// Keep one conversation across all dashboard tabs. Only send screen data on explicit questions.
(() => {
  'use strict';
  const el = name => document.getElementById('assistant-' + name);
  const root = document.getElementById('assistant');
  const launch = el('launch'), panel = el('panel'), log = el('log'), input = el('message');
  const quote = el('quote'), ask = el('ask'), mobile = window.matchMedia('(max-width: 640px), (max-height: 440px)');
  const starters = {
    '#market': ['这个资产最近表现如何？', '组合净值和行情为什么日期不同？'],
    '#macro': ['最近哪些宏观指标变化最大？', '美元指数和美债收益率走势一致吗？'],
    '#macro/fedscope': ['最近一次议息会议有哪些看点？', '本周有哪些美国数据要公布？'],
    '#industry': ['目前哪些行业估值分位最低？', '换个历史区间，排名变化大吗？'],
    '#industry/dividend': ['这个榜单的税后股息率怎么算？', '跟踪同一指数的基金有何差别？'],
    '#flow': ['沪深两市主力资金是流入还是流出？', '哪些行业净流入最多？'],
    '#flow/rotation': ['最近行业轮动速度如何？', '活跃股集中在哪些行业？'],
    '#flow/crowding': ['当前成交集中度处在什么水平？', '最近一个月拥挤度有何变化？'],
    '#flow/crowd': ['哪些行业交易最拥挤？', '成交占比和换手率有什么区别？'],
    '#flow/etf': ['最近资金流向哪些 ETF？', '份额增加最多的 ETF 有哪些？'],
    '#metals': ['人民币和美元金价的涨幅差在哪？', '近一个月金银比有什么变化？'],
    '#metals/reserves': ['哪些央行最近在增持黄金？', '中国黄金储备近一年有何变化？'],
    '#tracker': ['今天有没有明显放量？', '最近五个交易日资金流向哪些指数？']
  };
  const create = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    return node;
  };
  const read = node => (node?.innerText || '').trim().replace(/\s+/g, ' ');
  const clip = (text, length) => text.slice(0, length).replace(/[\uD800-\uDBFF]$/, '');
  let session = '', active = null, selected = null, citation = null;

  // Follow the resolved UI rather than reading an arbitrary fragment from the URL.
  function locationInfo() {
    const tab = document.querySelector('.tab.active');
    const section = document.getElementById('view-' + tab.dataset.view);
    const sub = section.querySelector('a[aria-current="page"][aria-controls]');
    const title = sub && sub.hash !== tab.hash ? read(sub) : (tab.getAttribute('aria-label') || read(tab));
    return {page: sub?.hash || tab.hash, title, scope: sub ? document.getElementById(sub.getAttribute('aria-controls')) : section};
  }

  function currentScreen() {
    const {page, title, scope} = locationInfo();
    const asset = scope.querySelector('.arow.sel');
    const filters = [];
    for (const control of scope.querySelectorAll('[aria-pressed=true],select,input[type=search],input[type=number]')) {
      if (!control.getClientRects().length) continue;
      const label = control.getAttribute('aria-label') || control.labels?.[0]?.firstChild?.textContent ||
        control.closest('[role=group]')?.getAttribute('aria-label');
      const value = control.tagName === 'SELECT' ? control.selectedOptions[0]?.textContent :
        control.tagName === 'INPUT' ? control.value : read(control);
      if (value) filters.push([label?.trim(), value].filter(Boolean).join(' '));
    }
    const dates = [...document.querySelectorAll('.top-in .asof,.top-in .live,#tk-time,#tk-money-date')]
      .filter(item => item.getClientRects().length).map(read);
    const selectedAsset = asset && document.getElementById('asset-' + asset.dataset.id);
    const readings = [read(scope.querySelector('#adetail')), read(selectedAsset)];
    for (const chart of scope.querySelectorAll('[role=slider][aria-valuetext]')) {
      if (chart.getClientRects().length) readings.push(chart.getAttribute('aria-valuetext'));
    }
    const context = {
      page, title, as_of: dates.join(' · '),
      asset: asset ? [asset.dataset.id, read(asset), asset.querySelector('[data-stamp]')?.title].join(' ') : '',
      filters: clip(filters.join(' · '), 600),
      reading: clip(readings.filter(Boolean).join(' · '), 750),
      quoted_from: citation?.from || '',
      screen: clip(read(scope), 3900)
    };
    // The server limits serialized context, including JSON escaping.
    while (JSON.stringify(context).length > 5700 && context.screen) context.screen = clip(context.screen, -200);
    return context;
  }

  function updatePage() {
    const {page, title} = locationInfo();
    el('page').textContent = title + ' · 全站可查';
    el('questions').replaceChildren(...starters[page].map(text => {
      const button = create('button', '', text);
      button.type = 'button';
      button.onclick = () => { input.value = text; compose(); input.focus(); };
      return button;
    }));
    ask.hidden = true;
  }

  function compose() {
    el('send').disabled = !input.value.trim();
    if (!CSS.supports('field-sizing', 'content')) {
      input.style.height = 'auto';
      input.style.height = input.scrollHeight + 'px';
    }
  }

  function toggle(open) {
    panel.hidden = !open;
    launch.setAttribute('aria-expanded', String(open));
    launch.setAttribute('aria-label', (open ? '收起' : '打开') + el('name').textContent);
    for (const item of [launch, document.querySelector('main'), document.querySelector('.top')]) {
      item.inert = open && mobile.matches;
    }
    if (open) {
      updatePage();
      compose();
      log.scrollTop = log.scrollHeight;
      if (!mobile.matches) input.focus({preventScroll: true});
    } else launch.focus({preventScroll: true});
  }

  function setCitation(data) {
    citation = data;
    quote.hidden = !data;
    quote.querySelector('span').textContent = data?.text || '';
  }

  function selectionChanged() {
    const selection = window.getSelection();
    ask.hidden = true;
    if (!selection?.rangeCount || selection.isCollapsed) return;
    const range = selection.getRangeAt(0), {scope, title, page} = locationInfo();
    if (!scope.contains(range.commonAncestorContainer)) return;
    const text = clip(selection.toString().trim(), 500);
    if (!text) return;
    // Preserve the surrounding metric when only the number was selected.
    const anchor = range.startContainer;
    const card = (anchor.parentElement || anchor).closest('article, .mcard, .tk-card, .pm-card, tr, .arow');
    selected = {text, from: [title, page, clip(read(card), 350)].join(' ')};
    const rect = range.getBoundingClientRect();
    ask.style.left = Math.max(8, Math.min(window.innerWidth - 100, rect.left)) + 'px';
    ask.style.top = Math.max(8, rect.top < 56 ? rect.bottom + 5 : rect.top - 45) + 'px';
    ask.hidden = false;
  }

  function references(sources) {
    const details = create('details', 'assistant-sources');
    details.append(create('summary', '', '查看依据'));
    for (const {href, title, detail} of sources) {
      const row = create('div', 'assistant-source');
      if (Object.hasOwn(starters, href)) {
        const link = create('a', '', title + ' ↗');
        link.href = href;
        link.onclick = () => { if (mobile.matches) toggle(false); };
        row.append(link);
      } else row.append(create('b', '', title));
      if (detail) row.append(create('span', '', detail));
      details.append(row);
    }
    return details;
  }

  function answerActions(message, selection, markdown, sources) {
    const actions = create('div', 'assistant-actions');
    if (sources?.length) actions.append(references(sources));
    const status = create('span', 'assistant-copy-status');
    status.setAttribute('role', 'status');
    const copy = create('button', 'assistant-copy');
    copy.type = 'button';
    copy.title = '复制问答为 Markdown';
    function feedback(state) {
      copy.dataset.state = state;
      copy.setAttribute('aria-label', state === 'copied' ? '复制成功' : copy.title);
      status.textContent = state === 'error' ? '复制失败，请重试' : '';
    }
    feedback('idle');
    let reset;
    copy.onclick = async () => {
      const quote = selection ? selection.split(/\r?\n/).map(line => '> ' + line).join('\n') + '\n\n' : '';
      const text = '## 提问\n\n' + quote + message + '\n\n## 回答\n\n' + markdown;
      try {
        await navigator.clipboard.writeText(text);
        feedback('copied');
      } catch {
        feedback('error');
      }
      clearTimeout(reset);
      reset = setTimeout(() => feedback('idle'), 1800);
    };
    actions.append(status, copy);
    return actions;
  }

  const post = (path, body, signal) => fetch('/api/agent/' + path, {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body), signal
  });

  async function readEvents(response, receive) {
    if (!response.ok || !response.body) throw Error();
    const reader = response.body.getReader(), decoder = new TextDecoder();
    let pending = '';
    try {
      while (true) {
        const {value, done} = await reader.read();
        pending += decoder.decode(value, {stream: !done});
        const frames = pending.split(/\r?\n\r?\n/);
        pending = done ? '' : frames.pop();
        for (const frame of frames) {
          const data = frame.split(/\r?\n/).filter(s => s.startsWith('data:')).map(s => s.slice(5)).join('\n');
          if (data && receive(JSON.parse(data))) return;
        }
        if (done) throw Error();
      }
    } finally { reader.releaseLock(); }
  }

  function busy(controller) {
    active = controller;
    log.setAttribute('aria-busy', String(!!controller));
    el('stop').hidden = !controller;
    el('send').hidden = !!controller;
    el('new').disabled = !!controller;
  }

  async function send() {
    const message = input.value.trim();
    if (!message || active) return;
    const body = {message, session_id: session, context: currentScreen(), selection: citation?.text || ''};
    const controller = new AbortController();
    busy(controller);
    el('starters').hidden = true;
    el('new').hidden = false;
    const question = create('div', 'assistant-question', message);
    if (citation) question.prepend(create('blockquote', '', citation.text));
    const progress = create('div', 'assistant-progress', '正在核对数据…');
    const answer = create('div', 'assistant-answer agent-markdown');
    // A Markdown construct may span many SSE frames. Batch DOM updates and
    // flush the final fragment on completion, interruption or cancellation.
    let markdown = '', pending = null;
    function paint() {
      pending = null;
      const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 50;
      window.renderAgentAnswer(answer, markdown);
      if (follow) log.scrollTop = log.scrollHeight;
    }
    log.append(question, answer, progress);
    log.scrollTop = log.scrollHeight;
    input.value = '';
    setCitation(null);
    compose();
    try {
      const response = await post('chat', body, controller.signal);
      await readEvents(response, event => {
        if (controller.signal.aborted) return true;
        const scroll = log.scrollHeight - log.scrollTop - log.clientHeight < 50;
        if (event.type === 'session') session = event.session_id;
        if (event.type === 'status') progress.textContent = event.text;
        if (event.type === 'delta') {
          progress.hidden = true;
          markdown += event.text;
          if (pending === null) pending = setTimeout(paint, 80);
        }
        if (event.type === 'error') {
          progress.hidden = false;
          progress.textContent = event.text || '暂时无法回答，请稍后再试。';
        }
        if (event.type === 'done') {
          progress.remove();
          log.append(answerActions(message, body.selection, markdown, event.sources));
        }
        if (scroll) log.scrollTop = log.scrollHeight;
        return event.type === 'done' || event.type === 'error';
      });
    } catch {
      progress.hidden = false;
      progress.textContent = controller.signal.aborted ? '已停止' : '暂时无法回答，请稍后再试。';
    } finally {
      if (pending !== null) {
        clearTimeout(pending);
        paint();
      }
      busy(null);
    }
  }

  function start({enabled, name, avatar}) {
    if (!enabled) return;
    el('name').textContent = name || '行情助手';
    root.dataset.avatar = avatar;
    launch.setAttribute('aria-label', '打开' + el('name').textContent);
    launch.onclick = () => toggle(panel.hidden);
    el('close').onclick = () => toggle(false);
    el('stop').onclick = () => active?.abort();
    el('new').onclick = () => {
      if (active) return;
      if (session) post('clear', {session_id: session}).catch(() => {});
      session = '';
      log.replaceChildren(el('starters'));
      el('starters').hidden = false;
      el('new').hidden = true;
      setCitation(null);
      input.value = '';
      compose();
      input.focus({preventScroll: true});
    };
    ask.onpointerdown = event => event.preventDefault();
    ask.onclick = () => {
      setCitation(selected);
      window.getSelection().removeAllRanges();
      toggle(true);
      input.focus({preventScroll: true});
    };
    quote.querySelector('button').onclick = () => setCitation(null);
    input.oninput = compose;
    input.onkeydown = event => {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault();
        send();
      }
    };
    el('compose').onsubmit = event => { event.preventDefault(); send(); };
    document.addEventListener('selectionchange', selectionChanged);
    document.addEventListener('scroll', () => { ask.hidden = true; }, true);
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && !panel.hidden && !document.querySelector('dialog[open]')) toggle(false);
    });
    mobile.addEventListener('change', () => { if (!panel.hidden) toggle(true); });
    window.addEventListener('hashchange', updatePage);
    root.hidden = false;
  }
  fetch('/api/agent/status', {cache: 'no-store'}).then(response => response.ok && response.json()).then(start).catch(() => {});
})();
