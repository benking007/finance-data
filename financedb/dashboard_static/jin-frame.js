'use strict';
// Each poll gets its own opaque origin and a fresh set of globals, even after a partial response.
if (window.parent !== window) {
  const metals = location.search === '?metals';
  const script = document.createElement('script');
  script.charset = 'gbk';
  script.referrerPolicy = 'no-referrer';
  script.src = 'https://res.huangjinjiage.com.cn/jin.js?_=' + Date.now();
  script.onload = () => parent.postMessage(metals ? {
    hf_XAU: window.hq_str_hf_XAU, hf_XAG: window.hq_str_hf_XAG,
    gds_AUTD: window.hq_str_gds_AUTD, gds_AGTD: window.hq_str_gds_AGTD,
  } : { hf_XAU: window.hq_str_hf_XAU, hf_OIL: window.hq_str_hf_OIL }, location.origin);
  script.onerror = () => parent.postMessage({}, location.origin);
  document.head.append(script);
}
