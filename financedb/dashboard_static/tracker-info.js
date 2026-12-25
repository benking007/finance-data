// Shared by static KPI labels and the dynamically created chart headings.
(() => {
  'use strict';
  const readings = {
    signal: ['成交与申赎信号', '合计成交额达到前 20 日同期均值的 1.3 倍，且主动净买入为正，标为有承接迹象。达到 1.8 倍时标为较强承接。',
      '收盘后可结合份额与净值，看当日资金是净申购还是净赎回。'],
    amount: ['合计成交额', '从开盘到报价时点，20 只重点 ETF 的成交金额之和。',
      '成交额反映交易热度。想看买卖方向，可结合主动净买入。'],
    volume: ['成交额放大倍数', '当前合计成交额 ÷ 前 20 日同期成交基准。盘中按每只 ETF 的历史成交进度折算，收盘后比较全天成交额。',
      '1.3 倍表示比平时多成交 30%，1.8 倍表示多成交 80%。'],
    active: ['估算主动净买入', '单只成交额 ×（外盘手数 − 内盘手数）÷（外盘手数 ＋ 内盘手数）。合计取 20 只之和。',
      '正值表示主动买盘较强，负值表示主动卖盘较强。份额是否增加，要看盘后申赎。'],
    weighted: ['池内加权涨跌', '每只 ETF 的涨跌幅乘以它在 20 只基金总规模中的占比，再相加。',
      '规模越大，对读数影响越大。可以和沪深300当日涨跌幅比较。'],
    tail: ['尾盘成交占比', '14:30 至收盘的成交额占全天成交额的比例。基准采用各 ETF 前 20 个完整交易日的尾盘占比，按当日成交额加权。',
      '例如平时占 15%，今天占 30%，尾盘集中度就是平时的 2 倍。'],
    flow: ['净申购金额估算', '每只 ETF 的份额变化乘以当日单位净值，再汇总 20 只。多日金额按交易日累加。',
      '正值为净申购，负值为净赎回。例如增加 2 亿份，净值 1.5 元，估算净申购 3 亿元。'],
    groups: ['按跟踪指数看资金流向', '将跟踪同一指数的重点 ETF 净申购金额相加，按金额从高到低排列。可切换单日和近 5、20、60 个交易日。',
      '看资金是集中在沪深300等大盘指数，还是向中小盘、成长指数扩散。'],
    percentile: ['当日净申购历史分位', '最近 242 个交易日内，净申购金额不高于当日的天数 ÷ 有效天数。',
      '分位 90% 表示当日金额超过或等于 90% 的样本。越接近 100%，净申购在这段历史中越靠前。'],
    shares: ['每日份额变化', '20 只重点 ETF 当日总份额减去上一交易日总份额，单位为亿份。',
      '连续红柱表示总份额连续增加。不同 ETF 的每份净值不同，金额大小可看净申购金额。'],
    accumulation: ['加仓指数与沪深300', '区间首个份额完整日记为 100。加仓指数按总份额折算，沪深300按同一基准日的收盘点位折算。对照图用双轴：左轴是加仓指数，右轴是沪深300。',
      '加仓指数到 110 表示总份额增加 10%。橙线上升、沪深300回落时，可再看哪些宽基有净申购。左右轴刻度各自对应当天线，不能直接比高度。'],
    events: ['放量净申购后的市场表现', '合计成交额达到前 20 日均额的 1.8 倍，且按净值估算的净申购金额为正，当天记作信号日。',
      '从信号日收盘起，分别看沪深300随后 5、20、60 个交易日的涨跌。每个信号日各算一次，只统计走完观察期的样本。'],
    drawdown: ['平均最大回撤', '从信号日收盘开始，每天计算沪深300收盘点位相对区间内此前最高收盘点位的跌幅，取最深的一次，再对各次信号求平均。',
      '例如先涨到 4,000 点，再回落至 3,600 点，期间回撤为 10%。'],
    balance: ['ETF 份额', '这只 ETF 已发行在外的基金份额，单位为亿份。',
      '份额随申购、赎回或折算变化。市场价格上涨本身不会增加份额。'],
    holding: ['汇金历史持仓', '参考页列出的汇金 2025 年报持有份额，单位为亿份。',
      '对比不同基金的持有份额，可以看出汇金当时主要持有哪些产品。'],
  };
  const dialog = document.getElementById('tk-info-dialog');
  function button(key) {
    const [title, calc, read] = readings[key];
    const el = document.createElement('button');
    el.type = 'button';
    el.className = 'tk-info';
    el.setAttribute('aria-label', title + '的指标解释');
    el.setAttribute('aria-haspopup', 'dialog');
    el.textContent = 'i';
    el.onclick = () => {
      document.getElementById('tk-info-title').textContent = title;
      document.getElementById('tk-info-calc').textContent = calc;
      document.getElementById('tk-info-read').textContent = read;
      dialog.showModal();
    };
    return el;
  }
  document.querySelectorAll('[data-tk-info]').forEach(node => node.append(button(node.dataset.tkInfo)));
  document.getElementById('tk-info-close').onclick = () => dialog.close();
  dialog.onclick = event => {
    if (event.target !== dialog) return;
    const box = dialog.getBoundingClientRect();
    if (event.clientX < box.left || event.clientX > box.right ||
        event.clientY < box.top || event.clientY > box.bottom) dialog.close();
  };
  window.TrackerInfo = {button};
})();
