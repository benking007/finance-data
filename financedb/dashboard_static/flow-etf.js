// ETF shares are reported in 万份. Monetary rows and aggregates are in 万元.
(() => {
  'use strict';

  const pageSize = 8;
  const amountFormat = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 2, minimumFractionDigits: 2});
  const sign = x => x > 0 ? 'up' : x < 0 ? 'down' : '';
  const signed = x => Number.isFinite(x) ? (x > 0 ? '+' : '') + amountFormat.format(x) : '—';
  const issueText = {factor: '复权因子变动', jump: '净值跳变', nav: '净值待补'};

  function rowOf(item, peak) {
    const tr = document.createElement('tr');
    const cell = (value, cls = '', col = 'td') => {
      const el = document.createElement(col);
      el.className = cls;
      el.textContent = value;
      tr.append(el);
      return el;
    };
    const note = (el, value, cls = '') => {
      const small = document.createElement('small');
      small.className = cls;
      small.textContent = value;
      el.append(small);
    };
    const label = cell(item.name, 'ef-name', 'th');
    label.scope = 'row';
    note(label, item.code);
    const shares = amountFormat.format(item.shares);
    const nav = Number.isFinite(item.nav) ? item.nav.toFixed(4) : '—';
    cell(shares, 'ef-wide');
    const change = cell(signed(item.change), sign(item.change));
    note(change, '共 ' + shares, 'ef-mobile');
    cell(nav, 'ef-wide');
    const amount = cell(signed(item.amount), 'ef-amount ' + sign(item.amount));
    if (item.issue) {
      note(amount, issueText[item.issue] || '暂不估算');
    } else {
      note(amount, '净值 ' + nav, 'ef-mobile');
      if (peak && item.amount) amount.style.setProperty('--proportion', Math.abs(item.amount) / peak);
    }
    return tr;
  }

  function mount(root) {
    // Only static markup goes through the HTML parser. API values use textContent.
    root.innerHTML = `
      <section class="ef-panel card" aria-label="ETF 份额与净申赎估算">
        <header>
          <h2>ETF 份额与净申赎估算</h2>
          <span class="ef-date"></span>
          <span class="ef-tag">沪深 ETF · T+1</span>
        </header>
        <div class="ef-notice reading-warning" role="status" hidden></div>
        <div class="ef-content">
          <div class="ef-stats">
            <div>样本净申赎估算<strong></strong></div>
            <div>净申购产品合计<strong></strong></div>
            <div>净赎回产品合计<strong></strong></div>
            <div>可估算 / 份额可比<strong></strong></div>
          </div>
          <div class="ef-filter">
            <input type="search" aria-label="搜索 ETF 名称或代码" placeholder="搜索 ETF 名称或代码">
            <select aria-label="ETF 排序">
              <option value="amount:desc">净申购额优先</option>
              <option value="amount:asc">净赎回额优先</option>
              <option value="change:desc">份额增加优先</option>
              <option value="change:asc">份额减少优先</option>
              <option value="shares:desc">总份额从多到少</option>
            </select>
          </div>
          <table aria-label="沪深 ETF 份额变化和净申赎估算明细">
            <thead><tr>
              <th scope="col">基金名称</th>
              <th scope="col" class="ef-wide">总份额<small>万份</small></th>
              <th scope="col">份额变化<small>万份</small></th>
              <th scope="col" class="ef-wide">单位净值<small>元</small></th>
              <th scope="col">估算净申赎<small>万元</small></th>
            </tr></thead>
            <tbody></tbody>
          </table>
          <div class="ef-pages">
            <span role="status"></span>
            <button type="button" aria-label="ETF 上一页">上一页</button>
            <button type="button" aria-label="ETF 下一页">下一页</button>
          </div>
          <details>
            <summary>数据来源与估算方法</summary>
            <p>来源为 Tushare ETF 份额规模及复权因子。交易所通常在次日提供数据，跨境 ETF 可能更晚。仅比较连续两个交易日都有有效份额的产品。</p>
            <p>估算净申赎额 = 份额变化 × 当日单位净值。正值代表估算净申购，负值代表估算净赎回。该金额未计交易费用等差异，不能视作实际现金流。</p>
            <p>复权因子变化或净值单日变动达到 20% 时保留原始份额差，暂停估算金额。分红、拆分和折算都可能影响比较。缺少复权因子时，仅对两日净值均有效且通过跳变检查的产品估算。</p>
            <p class="ef-coverage"></p>
          </details>
        </div>
      </section>`;
    const find = selector => root.querySelector(selector);
    const panel = find('.ef-panel'), search = find('input'), order = find('select');
    const [prev, next] = panel.querySelectorAll('button');
    const stats = panel.querySelectorAll('.ef-stats strong');
    let data, page = 0;

    function paint() {
      const q = search.value.trim().toLowerCase();
      const [key, direction] = order.value.split(':');
      const rows = data.items.filter(row => !q || (row.name + ' ' + row.code).toLowerCase().includes(q));
      rows.sort((a, b) => {
        if (a[key] == null || b[key] == null) return Number(a[key] == null) - Number(b[key] == null);
        return direction === 'asc' ? a[key] - b[key] : b[key] - a[key];
      });
      const pages = Math.ceil(rows.length / pageSize);
      page = Math.max(0, Math.min(page, pages - 1));
      const visible = rows.slice(page * pageSize, (page + 1) * pageSize);
      const peak = Math.max(0, ...visible.map(item => Math.abs(item.amount || 0)));
      find('tbody').replaceChildren(...visible.map(item => rowOf(item, peak)));
      find('.ef-pages span').textContent = rows.length
        ? `共 ${rows.length} 只 · 第 ${page + 1} / ${pages} 页` : '没有匹配的 ETF';
      prev.disabled = page === 0;
      next.disabled = page + 1 >= pages;
    }

    search.oninput = order.onchange = () => { page = 0; paint(); };
    prev.onclick = () => { page--; paint(); };
    next.onclick = () => { page++; paint(); };

    panel.update = fresh => {
      const messages = [];
      const notice = find('.ef-notice');
      const ready = Boolean(fresh?.items?.length);
      find('.ef-content').hidden = !ready;
      find('.ef-date').textContent = ready ? `${fresh.previous} → ${fresh.asOf}` : '';
      if (!ready) {
        data = {items: []};
        find('tbody').replaceChildren();
        stats.forEach(stat => { stat.textContent = ''; });
        find('.ef-coverage').textContent = '';
        messages.push(fresh?.reason || '暂无可比份额数据。');
      } else {
        if (data?.asOf !== fresh.asOf) page = 0;
        data = fresh;
        if (data.latest > data.asOf) messages.push(`${data.latest} 的份额数据暂无法比较，沿用上一个可比区间。`);
        else if (data.behindIndex > 1) messages.push(`可比份额滞后上证指数日线 ${data.behindIndex} 个交易日。`);
        if (!data.totals) messages.push('可估算金额的产品数未达汇总要求，暂不合计。');
        const excluded = data.matched - data.valued;
        if (excluded > 0) {
          const counts = Object.entries(issueText).map(([code, text]) => {
            const n = data.items.filter(i => i.amount == null && i.issue === code).length;
            return n ? text + ' ' + n + ' 只' : '';
          }).filter(Boolean);
          messages.push(`可比样本中 ${excluded} 只未计入金额${counts.length ? '（'+counts.join('、')+'）' : ''}。`);
        }
        if (data.checked < data.matched) {
          messages.push(`${data.matched - data.checked} 只缺少复权因子，拆分及折算风险未完全核实。该项单独提示，不重复扣减。`);
        }
        ['net', 'in', 'out'].forEach((key, i) => {
          const value = data.totals?.[key];
          stats[i].className = sign(value);
          stats[i].textContent = value == null ? '—' : Math.abs(value) >= 10000
            ? signed(value / 10000) + ' 亿元' : signed(value) + ' 万元';
        });
        stats[3].textContent = `${data.valued} / ${data.matched} 只`;
        find('.ef-coverage').textContent =
          `沪深两市各自的可比产品数须达到缓存期内单日有效产品数峰值的 ${data.minimumPct}%。` +
          `两市各自可估算金额的产品数也须达到可比产品数的 ${data.minimumPct}% 才显示合计。` +
          `本期另有 ${data.unmatched} 只仅一日有有效份额，未纳入比较。`;
        paint();
      }
      notice.hidden = !messages.length;
      notice.textContent = messages.join(' ');
    };
    return panel;
  }

  window.renderFlowETF = (root, data) => {
    const panel = root.querySelector('.ef-panel') || mount(root);
    panel.update(data);
  };
})();
