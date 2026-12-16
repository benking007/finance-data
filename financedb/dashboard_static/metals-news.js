'use strict';
// The daily dashboard response can arrive after a newer news page. Only use it while
// waiting for the first news response, never to replace a live result or a denial.
window.metalsNews = (() => {
  const list = document.getElementById('pm-news-list');
  const message = document.getElementById('pm-news-message');
  const latest = document.getElementById('pm-news-latest');
  const checked = document.getElementById('pm-news-checked');
  const refresh = document.getElementById('pm-news-refresh');
  const interval = 30000;
  let visible = false, pending = null, timer = null, received = false, failed = false, previous = '';

  function renderRows(news) {
    const signature = JSON.stringify(news);
    if (signature === previous) return;
    const rows = news.map((item) => {
      const li = document.createElement('li'), time = document.createElement('time');
      const topic = document.createElement('span'), title = document.createElement('div');
      time.textContent = item.time;
      topic.textContent = item.topic;
      if (/^https:\/\/(?:[a-z0-9-]+\.)*sina\.(?:com\.cn|cn)\//.test(item.url)) {
        const link = document.createElement('a');
        link.href = item.url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = item.title;
        title.append(link);
      } else title.textContent = item.title;
      li.append(time, topic, title);
      return li;
    });
    list.replaceChildren(...rows);
    list.hidden = !rows.length;
    previous = signature;
  }

  function notice(text, warning = false) {
    message.textContent = text || '';
    message.hidden = !text;
    message.className = warning ? 'reading-warning' : 'pm-muted';
  }

  function archive(data) {
    if (received || !Array.isArray(data.news)) return;
    renderRows(data.news);
    if (!failed) notice(data.news.length ? '正在核对最新快讯…' : data.newsReason);
  }

  function render(data) {
    if (!Array.isArray(data?.news) || !['ok','stale','forbidden'].includes(data.status)) throw Error('invalid news');
    const ms = Date.parse(data.checkedAt);
    const stamp = Number.isFinite(ms) ? new Date(ms + 8 * 3600000).toISOString().slice(5,19).replace('T', ' ') : '';
    const denied = data.status === 'forbidden';
    renderRows(denied ? [] : data.news);
    latest.textContent = data.sourceLatest && !denied ? '最新焦点 ' + data.sourceLatest.slice(5) : '';
    checked.textContent = stamp && !denied ? '上次成功检查 ' + stamp : '';
    if (denied) notice('看板暂时无权读取新浪快讯', true);
    else if (data.status === 'stale') notice((data.newsReason || '快讯刷新失败') +
      (data.news.length ? '。以下为已缓存的快讯。' : '。暂无可显示的快讯。'), true);
    else notice(data.news.length ? '' : data.newsReason || '近一周暂无匹配的焦点快讯');
    received = true;
  }

  async function poll() {
    if (!visible || pending) return;
    clearTimeout(timer);
    const request = new AbortController();
    pending = request;
    refresh.disabled = true;
    const timeout = setTimeout(() => request.abort(), 9000);
    try {
      const response = await fetch('/api/metals/news', { cache:'no-store', signal:request.signal });
      if (pending !== request) return;
      if ([401,403].includes(response.status)) {
        render({news:[],status:'forbidden'});
        return;
      }
      if (!response.ok) throw Error('news unavailable');
      const data = await response.json();
      if (pending === request) { render(data); failed = false; }
    } catch {
      if (pending === request) {
        failed = true;
        notice('快讯连接中断，稍后自动重试。' + (list.hidden ? '' : '以下为上次读取的快讯。'), true);
      }
    } finally {
      clearTimeout(timeout);
      if (pending === request) {
        pending = null;
        refresh.disabled = false;
        if (visible) timer = setTimeout(poll, interval);
      }
    }
  }

  function active(show) {
    if (visible === show) return;
    visible = show;
    if (show) { poll(); return; }
    clearTimeout(timer);
    pending?.abort();
    pending = null;
    refresh.disabled = false;
  }

  refresh.onclick = poll;
  return { active, archive };
})();
