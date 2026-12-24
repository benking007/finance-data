// Shared by the public chat and the two workbench previews. Only use Marked's
// lexer. Model text cannot supply DOM names, attributes, URLs or HTML.
(() => {
  'use strict';
  const tags = {
    paragraph: 'p', strong: 'strong', em: 'em', del: 'del', blockquote: 'blockquote',
    list_item: 'li', hr: 'hr', br: 'br', codespan: 'code'
  };

  function child(parent, name) {
    const node = document.createElement(name);
    parent.append(node);
    return node;
  }

  function table(parent, token) {
    const wrap = child(parent, 'div');
    wrap.className = 'agent-table';
    const table = child(wrap, 'table');
    function row(group, cells, tag) {
      const tr = child(group, 'tr');
      for (const cell of cells) {
        const td = child(tr, tag);
        if (cell.align === 'right' || cell.align === 'center') td.className = 'align-' + cell.align;
        render(td, cell.tokens);
      }
    }
    row(child(table, 'thead'), token.header, 'th');
    const body = child(table, 'tbody');
    for (const cells of token.rows) row(body, cells, 'td');
  }

  function render(parent, tokens) {
    for (const token of tokens) {
      const type = token.type;
      if (type === 'space') continue;
      if (type === 'table') {
        table(parent, token);
      } else if (type === 'list') {
        const list = child(parent, token.ordered ? 'ol' : 'ul');
        if (token.ordered) list.start = token.start;
        render(list, token.items);
      } else if (type === 'heading') {
        render(child(parent, token.depth <= 2 ? 'h3' : 'h4'), token.tokens);
      } else if (type === 'code') {
        child(child(parent, 'pre'), 'code').textContent = token.text;
      } else if (Object.hasOwn(tags, type)) {
        const node = child(parent, tags[type]);
        if (token.tokens) render(node, token.tokens);
        else if (type === 'codespan') node.textContent = token.text;
      } else if (token.tokens) {
        // Keep the label of a link, never a clickable destination.
        render(parent, token.tokens);
      } else {
        parent.append(token.text ?? token.raw);
      }
    }
  }

  window.renderAgentAnswer = (element, text) => {
    try {
      const fragment = document.createDocumentFragment();
      render(fragment, window.marked.lexer(text, {gfm: true, breaks: true}));
      element.replaceChildren(fragment);
    } catch {
      element.textContent = text;
    }
  };
})();
