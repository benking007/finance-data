'use strict';
// Each poll gets its own opaque origin and a fresh set of globals, even after a partial response.
if (window.parent !== window) {
  const script = document.createElement('script');
  script.charset = 'gbk';
  script.referrerPolicy = 'no-referrer';
  script.src = 'https://res.huangjinjiage.com.cn/jin.js?_=' + Date.now();
  script.onload = () => parent.postMessage({ hf_XAU: window.hq_str_hf_XAU, hf_OIL: window.hq_str_hf_OIL }, location.origin);
  script.onerror = () => parent.postMessage({}, location.origin);
  document.head.append(script);
}
