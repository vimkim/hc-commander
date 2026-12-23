(function () {
  "use strict";

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function safeHref(raw) {
    const trimmed = String(raw || "").trim();
    if (/^https?:\/\//i.test(trimmed)) return trimmed;
    return null;
  }

  function copyWithFeedback(btn, text) {
    const done = function () {
      const prev = btn.textContent;
      btn.textContent = "Copied";
      window.setTimeout(function () {
        btn.textContent = prev || "Copy";
      }, 1400);
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done).catch(function () {
        fallbackCopy(text, done);
      });
      return;
    }
    fallbackCopy(text, done);
  }

  function fallbackCopy(text, onDone) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    try {
      if (document.execCommand("copy")) onDone();
    } catch (e) {
      // ignore
    }
    document.body.removeChild(ta);
  }

  function formatRelTimeShort(iso) {
    if (!iso) return "";
    const ms = Date.parse(iso);
    if (!Number.isFinite(ms)) return "";
    const diffSec = Math.max(0, Math.floor((Date.now() - ms) / 1000));
    if (diffSec < 60) return diffSec + "s ago";
    const diffMin = Math.floor(diffSec / 60);
    if (diffMin < 60) return diffMin + "m ago";
    const diffHr = Math.floor(diffMin / 60);
    if (diffHr < 24) return diffHr + "h ago";
    return Math.floor(diffHr / 24) + "d ago";
  }

  function appendInlineNodes(parent, text) {
    const src = String(text || "");
    const tokenRe = /(`[^`]+`|\*\*[^*\n]+?\*\*|\*[^*\n]+?\*|~~[^~\n]+?~~|\[[^\]]+\]\([^)\s]+\)|https?:\/\/[^\s<>()]+)/g;
    let cursor = 0;
    let match;
    while ((match = tokenRe.exec(src)) !== null) {
      if (match.index > cursor) {
        parent.appendChild(document.createTextNode(src.slice(cursor, match.index)));
      }
      const tok = match[0];
      if (tok.startsWith("`") && tok.endsWith("`") && tok.length >= 2) {
        parent.appendChild(el("code", "", tok.slice(1, -1)));
      } else if (tok.startsWith("**") && tok.endsWith("**") && tok.length > 4) {
        const strong = el("strong");
        appendInlineNodes(strong, tok.slice(2, -2));
        parent.appendChild(strong);
      } else if (tok.startsWith("*") && tok.endsWith("*") && tok.length > 2) {
        const em = el("em");
        appendInlineNodes(em, tok.slice(1, -1));
        parent.appendChild(em);
      } else if (tok.startsWith("~~") && tok.endsWith("~~") && tok.length > 4) {
        const del = el("del");
        appendInlineNodes(del, tok.slice(2, -2));
        parent.appendChild(del);
      } else if (tok.startsWith("[")) {
        const mLink = /^\[([^\]]+)\]\(([^)\s]+)\)$/.exec(tok);
        const url = mLink ? safeHref(mLink[2]) : null;
        if (mLink && url) {
          const a = el("a", "", mLink[1]);
          a.href = url;
          a.target = "_blank";
          a.rel = "noreferrer noopener";
          parent.appendChild(a);
        } else {
          parent.appendChild(document.createTextNode(tok));
        }
      } else if (/^https?:\/\//i.test(tok)) {
        const trimmedUrl = tok.replace(/[.,;:!?)]+$/, "");
        const trailing = tok.slice(trimmedUrl.length);
        const url = safeHref(trimmedUrl);
        if (url) {
          const a = el("a", "", trimmedUrl);
          a.href = url;
          a.target = "_blank";
          a.rel = "noreferrer noopener";
          parent.appendChild(a);
          if (trailing) parent.appendChild(document.createTextNode(trailing));
        } else {
          parent.appendChild(document.createTextNode(tok));
        }
      } else {
        parent.appendChild(document.createTextNode(tok));
      }
      cursor = tokenRe.lastIndex;
    }
    if (cursor < src.length) {
      parent.appendChild(document.createTextNode(src.slice(cursor)));
    }
  }

  function buildDiffElement(diffText) {
    const wrap = el("div", "sr-diff");
    const lines = String(diffText || "").split("\n");
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];
      let cls = "sr-diff-line";
      if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff --git") || line.startsWith("index ")) {
        cls += " sr-diff-meta";
      } else if (line.startsWith("@@")) {
        cls += " sr-diff-hunk";
      } else if (line.startsWith("+")) {
        cls += " sr-diff-add";
      } else if (line.startsWith("-")) {
        cls += " sr-diff-del";
      }
      wrap.appendChild(el("div", cls, line));
    }
    return wrap;
  }

  function buildCodeBlock(codeText, language) {
    const lang = String(language || "").trim().toLowerCase();
    if (lang === "diff" || /^diff --git /m.test(codeText) || (/^---\s/m.test(codeText) && /^@@\s/m.test(codeText))) {
      return buildDiffElement(codeText);
    }
    const wrap = el("div", "sr-code-wrap");
    const head = el("div", "sr-code-head");
    head.appendChild(el("span", "", lang || "code"));
    const copyBtn = el("button", "sr-copy-btn", "Copy");
    copyBtn.type = "button";
    copyBtn.addEventListener("click", function () {
      copyWithFeedback(copyBtn, codeText);
    });
    head.appendChild(copyBtn);
    wrap.appendChild(head);
    const pre = el("pre", "sr-code-pre", codeText);
    wrap.appendChild(pre);
    return wrap;
  }

  function splitTableRow(line) {
    let trimmed = line.trim();
    if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
    if (trimmed.endsWith("|")) trimmed = trimmed.slice(0, -1);
    return trimmed.split("|").map(function (c) { return c.trim(); });
  }

  function isTableSep(line) {
    return /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
  }

  function renderMarkdown(markdownText) {
    const root = el("div", "sr-md");
    const lines = String(markdownText || "").replace(/\r\n?/g, "\n").split("\n");
    let i = 0;

    function isBlockStart(line, nextLine) {
      const s = line.trim();
      if (!s) return true;
      if (/^```/.test(s)) return true;
      if (/^#{1,4}\s+/.test(s)) return true;
      if (/^(?:[-*_]){3,}\s*$/.test(s)) return true;
      if (/^>\s?/.test(s)) return true;
      if (/^[-*+]\s+/.test(s) || /^\d+\.\s+/.test(s)) return true;
      if (s.includes("|") && nextLine !== undefined && isTableSep(nextLine)) return true;
      return false;
    }

    while (i < lines.length) {
      const raw = lines[i];
      const trimmed = raw.trim();

      if (!trimmed) {
        i += 1;
        continue;
      }

      // Fenced code block
      const fenceMatch = /^```([^\s`]*)\s*$/.exec(trimmed);
      if (fenceMatch) {
        const lang = fenceMatch[1] || "";
        const codeLines = [];
        i += 1;
        while (i < lines.length && !/^```\s*$/.test(lines[i].trim())) {
          codeLines.push(lines[i]);
          i += 1;
        }
        if (i < lines.length && /^```\s*$/.test(lines[i].trim())) i += 1;
        root.appendChild(buildCodeBlock(codeLines.join("\n"), lang));
        continue;
      }

      // Headings
      const hMatch = /^(#{1,4})\s+(.+)$/.exec(trimmed);
      if (hMatch) {
        const h = el("h" + hMatch[1].length);
        appendInlineNodes(h, hMatch[2]);
        root.appendChild(h);
        i += 1;
        continue;
      }

      // Horizontal rule
      if (/^(?:[-*_]){3,}\s*$/.test(trimmed)) {
        root.appendChild(document.createElement("hr"));
        i += 1;
        continue;
      }

      // GFM table
      if (trimmed.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
        const headers = splitTableRow(lines[i]);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
          rows.push(splitTableRow(lines[i]));
          i += 1;
        }
        const wrap = el("div", "sr-table-wrap");
        const table = document.createElement("table");
        const thead = document.createElement("thead");
        const headTr = document.createElement("tr");
        headers.forEach(function (hCell) {
          const th = document.createElement("th");
          appendInlineNodes(th, hCell);
          headTr.appendChild(th);
        });
        thead.appendChild(headTr);
        table.appendChild(thead);
        const tbody = document.createElement("tbody");
        rows.forEach(function (rCells) {
          const tr = document.createElement("tr");
          for (let c = 0; c < headers.length; c += 1) {
            const td = document.createElement("td");
            appendInlineNodes(td, rCells[c] || "");
            tr.appendChild(td);
          }
          tbody.appendChild(tr);
        });
        table.appendChild(tbody);
        wrap.appendChild(table);
        root.appendChild(wrap);
        continue;
      }

      // Blockquote
      if (/^>\s?/.test(trimmed)) {
        const qLines = [];
        while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
          qLines.push(lines[i].trim().replace(/^>\s?/, ""));
          i += 1;
        }
        const bq = document.createElement("blockquote");
        bq.appendChild(renderMarkdown(qLines.join("\n")));
        root.appendChild(bq);
        continue;
      }

      // Unordered / Ordered list
      if (/^[-*+]\s+/.test(trimmed) || /^\d+\.\s+/.test(trimmed)) {
        const ordered = /^\d+\.\s+/.test(trimmed);
        const list = document.createElement(ordered ? "ol" : "ul");
        while (i < lines.length) {
          const cur = lines[i].trim();
          const itemMatch = ordered ? /^\d+\.\s+(.*)$/.exec(cur) : /^[-*+]\s+(.*)$/.exec(cur);
          if (!itemMatch) break;
          const li = document.createElement("li");
          const itemParts = [itemMatch[1]];
          i += 1;
          while (
            i < lines.length &&
            lines[i].trim() &&
            /^\s{2,}/.test(lines[i]) &&
            !/^[-*+]\s+/.test(lines[i].trim()) &&
            !/^\d+\.\s+/.test(lines[i].trim())
          ) {
            itemParts.push(lines[i].trim());
            i += 1;
          }
          appendInlineNodes(li, itemParts.join(" "));
          list.appendChild(li);
        }
        root.appendChild(list);
        continue;
      }

      // Paragraph
      const pLines = [];
      while (i < lines.length && !isBlockStart(lines[i], lines[i + 1])) {
        pLines.push(lines[i].trim());
        i += 1;
      }
      if (pLines.length === 0) {
        pLines.push(trimmed);
        i += 1;
      }
      const p = document.createElement("p");
      appendInlineNodes(p, pLines.join(" "));
      root.appendChild(p);
    }

    return root;
  }

  function turnPlainText(turn) {
    const out = [];
    const parts = Array.isArray(turn.parts) ? turn.parts : [];
    for (let i = 0; i < parts.length; i += 1) {
      const p = parts[i];
      if (p.text) out.push(p.text);
      else if (p.diff) out.push(p.diff);
      else if (p.summary) out.push(p.summary);
    }
    return out.join("\n\n");
  }

  function create(containerEl, promptSlotEl, callbacks) {
    const cb = callbacks || {};
    const openDetails = new Map();
    const expandedPrompts = new Map();
    let lastRevision = null;
    let lastView = null;
    let lastAuth = null;
    let followBottom = true;
    let pendingView = null;
    let pendingAuth = null;
    let selectionHeld = false;

    function isNearBottom() {
      return containerEl.scrollHeight - containerEl.scrollTop - containerEl.clientHeight < 36;
    }

    function updateJumpButton() {
      const btn = containerEl.querySelector(".sr-jump-btn");
      if (!btn) return;
      const shouldShow = !isNearBottom() && containerEl.scrollHeight > containerEl.clientHeight + 40;
      btn.style.display = shouldShow ? "" : "none";
    }

    containerEl.addEventListener("scroll", function () {
      followBottom = isNearBottom();
      updateJumpButton();
    });

    function selectionInsideContainer() {
      const sel = document.getSelection();
      if (!sel || sel.isCollapsed) return false;
      try {
        return sel.containsNode(containerEl, true);
      } catch (e) {
        return false;
      }
    }

    document.addEventListener("selectionchange", function () {
      if (containerEl.style.display === "none") {
        selectionHeld = false;
        return;
      }
      const held = selectionInsideContainer();
      if (held && !selectionHeld) {
        selectionHeld = true;
        const pill = containerEl.querySelector(".sr-selection-pill");
        if (pill) pill.style.display = "";
      } else if (!held && selectionHeld) {
        selectionHeld = false;
        if (pendingView !== null) {
          const v = pendingView;
          const a = pendingAuth;
          pendingView = null;
          pendingAuth = null;
          render(v, { authenticated: a });
        } else {
          const pill = containerEl.querySelector(".sr-selection-pill");
          if (pill) pill.style.display = "none";
        }
      }
    });

    function renderPrompt(prompt, authenticated) {
      if (!promptSlotEl) return;
      promptSlotEl.innerHTML = "";
      if (!prompt || !Array.isArray(prompt.options) || prompt.options.length === 0) {
        promptSlotEl.style.display = "none";
        return;
      }
      const card = el("div", "sr-prompt-card");
      card.appendChild(el("div", "sr-prompt-title", prompt.title || "Action required"));
      if (prompt.detail) {
        card.appendChild(el("pre", "sr-prompt-detail", prompt.detail));
      }
      const actions = el("div", "sr-prompt-actions");
      if (authenticated) {
        prompt.options.forEach(function (opt) {
          const styleCls = opt.style === "primary" ? " primary" : (opt.style === "danger" ? " danger" : "");
          const btn = el("button", "sr-prompt-btn" + styleCls, opt.label);
          btn.type = "button";
          btn.addEventListener("click", function () {
            if (typeof cb.onPromptOption === "function") cb.onPromptOption(opt);
          });
          actions.appendChild(btn);
        });
      } else {
        const signBtn = el("button", "link-btn", "Sign in to respond to prompt");
        signBtn.type = "button";
        signBtn.setAttribute("data-open-signin", "1");
        actions.appendChild(signBtn);
      }
      card.appendChild(actions);
      promptSlotEl.appendChild(card);
      promptSlotEl.style.display = "block";
    }

    function buildPartNode(part) {
      if (part.kind === "markdown") {
        return renderMarkdown(part.text || "");
      }
      if (part.kind === "diff") {
        return buildDiffElement(part.diff || part.text || "");
      }
      if (part.kind === "code") {
        return buildCodeBlock(part.text || "", part.language || "");
      }
      if (part.kind === "raw") {
        return el("pre", "sr-code-pre", part.text || "");
      }
      if (part.kind === "status") {
        return el("div", "sr-status-line", part.text || part.summary || "");
      }
      if (part.kind === "thinking") {
        const det = el("details", "sr-details sr-thinking");
        const key = part.id || ("thinking:" + (part.summary || ""));
        let bodyBuilt = false;
        function ensureBody() {
          if (bodyBuilt) return;
          bodyBuilt = true;
          const body = el("div", "sr-details-body");
          body.appendChild(el("pre", "sr-thinking-text", part.text || ""));
          det.appendChild(body);
        }
        if (openDetails.get(key)) {
          det.open = true;
          ensureBody();
        }
        det.addEventListener("toggle", function () {
          openDetails.set(key, det.open);
          if (det.open) ensureBody();
        });
        det.appendChild(el("summary", "", part.summary || "Thinking"));
        return det;
      }
      if (part.kind === "tool") {
        const det = el("details", "sr-details sr-tool");
        const key = part.id || ("tool:" + (part.name || "") + ":" + (part.summary || ""));
        const hasDetail = Boolean(part.diff || part.input_text || part.output_text);
        let bodyBuilt = false;
        function ensureBody() {
          if (bodyBuilt || !hasDetail) return;
          bodyBuilt = true;
          const body = el("div", "sr-details-body");
          if (part.diff) {
            body.appendChild(el("div", "sr-io-label", "Diff"));
            body.appendChild(buildDiffElement(part.diff));
          }
          if (part.input_text) {
            body.appendChild(el("div", "sr-io-label", "Input"));
            body.appendChild(el("pre", "sr-io-pre", part.input_text));
          }
          if (part.output_text) {
            body.appendChild(el("div", "sr-io-label", part.error ? "Error Output" : "Output"));
            body.appendChild(el("pre", "sr-io-pre", part.output_text));
          }
          det.appendChild(body);
        }
        const sum = document.createElement("summary");
        const dotCls = "sr-tool-dot" + (part.error ? " is-error" : (part.state === "pending" ? " is-pending" : ""));
        sum.appendChild(el("span", dotCls));
        sum.appendChild(el("span", "sr-tool-name", part.name || "tool"));
        sum.appendChild(el("span", "sr-tool-summary", part.summary || ""));
        det.appendChild(sum);
        if (openDetails.get(key)) {
          det.open = true;
          ensureBody();
        }
        det.addEventListener("toggle", function () {
          openDetails.set(key, det.open);
          if (det.open) ensureBody();
        });
        return det;
      }
      return el("div", "", part.text || "");
    }

    function render(view, opts) {
      const authenticated = Boolean(opts && opts.authenticated);
      if (!view) {
        containerEl.innerHTML = "";
        containerEl.appendChild(el("div", "sr-empty", "No structured screen view available."));
        renderPrompt(null, authenticated);
        lastRevision = null;
        lastView = null;
        return;
      }

      if (selectionHeld) {
        pendingView = view;
        pendingAuth = authenticated;
        renderPrompt(view.prompt, authenticated);
        return;
      }

      if (lastRevision && view.revision && view.revision === lastRevision) {
        if (lastAuth !== authenticated) {
          renderPrompt(view.prompt, authenticated);
          lastAuth = authenticated;
        }
        return;
      }

      const shouldFollow = followBottom;
      const prevScrollTop = containerEl.scrollTop;
      lastRevision = view.revision || null;
      lastView = view;
      lastAuth = authenticated;

      const frag = document.createDocumentFragment();
      const selPill = el("div", "sr-selection-pill", "Updates paused while text is selected");
      selPill.style.display = "none";
      frag.appendChild(selPill);

      if (view.truncated) {
        frag.appendChild(
          el(
            "div",
            "sr-banner-note",
            "Showing the latest " + (view.turns ? view.turns.length : 0) + " of " + (view.total_turns || "many") + " turns."
          )
        );
      }

      const turns = Array.isArray(view.turns) ? view.turns : [];
      if (turns.length === 0) {
        frag.appendChild(el("div", "sr-empty", "Screen is currently empty."));
      }

      for (let t = 0; t < turns.length; t += 1) {
        const turn = turns[t];
        const role = turn.role || "assistant";
        const card = el("section", "sr-turn sr-turn-" + role);

        const head = el("div", "sr-turn-head");
        const meta = el("div", "sr-turn-meta");
        meta.appendChild(el("span", "sr-role-badge", role === "user" ? "Prompt" : role));
        if (turn.model) meta.appendChild(el("span", "sr-model-pill", turn.model));
        const rel = formatRelTimeShort(turn.ts);
        if (rel) meta.appendChild(el("span", "", rel));
        head.appendChild(meta);

        const plain = turnPlainText(turn);
        if (plain) {
          const copyBtn = el("button", "sr-copy-btn", "Copy");
          copyBtn.type = "button";
          copyBtn.addEventListener("click", function () {
            copyWithFeedback(copyBtn, plain);
          });
          head.appendChild(copyBtn);
        }
        card.appendChild(head);

        const parts = Array.isArray(turn.parts) ? turn.parts : [];
        if (role === "user" && parts.length === 1 && parts[0].kind === "markdown") {
          const bodyText = parts[0].text || "";
          const isLong = bodyText.length > 520 || bodyText.split("\n").length > 10;
          const bodyWrap = el("div", "sr-user-body");
          const expanded = Boolean(expandedPrompts.get(turn.id));
          if (isLong && !expanded) bodyWrap.classList.add("sr-folded");
          bodyWrap.appendChild(buildPartNode(parts[0]));
          card.appendChild(bodyWrap);
          if (isLong) {
            const foldBtn = el("button", "sr-fold-btn", expanded ? "Collapse prompt" : "Show full prompt");
            foldBtn.type = "button";
            foldBtn.addEventListener("click", function () {
              const next = !expandedPrompts.get(turn.id);
              expandedPrompts.set(turn.id, next);
              bodyWrap.classList.toggle("sr-folded", !next);
              foldBtn.textContent = next ? "Collapse prompt" : "Show full prompt";
            });
            card.appendChild(foldBtn);
          }
        } else {
          for (let p = 0; p < parts.length; p += 1) {
            card.appendChild(buildPartNode(parts[p]));
          }
        }
        frag.appendChild(card);
      }

      const chrome = Array.isArray(view.chrome) ? view.chrome : [];
      if (chrome.length > 0) {
        const chromeDet = el("details", "sr-details sr-chrome");
        if (openDetails.get("__chrome__")) chromeDet.open = true;
        chromeDet.addEventListener("toggle", function () {
          openDetails.set("__chrome__", chromeDet.open);
        });
        chromeDet.appendChild(el("summary", "", "Terminal chrome (" + chrome.length + " lines)"));
        const body = el("div", "sr-details-body");
        body.appendChild(el("pre", "sr-io-pre", chrome.join("\n")));
        chromeDet.appendChild(body);
        frag.appendChild(chromeDet);
      }

      const jumpBtn = el("button", "sr-jump-btn", "Jump to latest");
      jumpBtn.type = "button";
      jumpBtn.style.display = "none";
      jumpBtn.addEventListener("click", function () {
        followBottom = true;
        containerEl.scrollTop = containerEl.scrollHeight;
        updateJumpButton();
      });
      frag.appendChild(jumpBtn);

      containerEl.innerHTML = "";
      containerEl.appendChild(frag);
      renderPrompt(view.prompt, authenticated);

      if (shouldFollow) {
        containerEl.scrollTop = containerEl.scrollHeight;
      } else {
        containerEl.scrollTop = prevScrollTop;
      }
      updateJumpButton();
    }

    function updateAuth(authenticated) {
      if (lastView) {
        renderPrompt(lastView.prompt, Boolean(authenticated));
      } else {
        renderPrompt(null, Boolean(authenticated));
      }
      lastAuth = Boolean(authenticated);
    }

    function reset() {
      openDetails.clear();
      expandedPrompts.clear();
      lastRevision = null;
      lastView = null;
      lastAuth = null;
      followBottom = true;
      pendingView = null;
      pendingAuth = null;
      selectionHeld = false;
      containerEl.innerHTML = "";
      if (promptSlotEl) {
        promptSlotEl.innerHTML = "";
        promptSlotEl.style.display = "none";
      }
    }

    function scrollToBottomIfFollowing() {
      if (followBottom) {
        containerEl.scrollTop = containerEl.scrollHeight;
      }
      updateJumpButton();
    }

    return {
      render: render,
      updateAuth: updateAuth,
      reset: reset,
      scrollToBottomIfFollowing: scrollToBottomIfFollowing,
    };
  }

  window.HccScreenRenderer = {
    create: create,
    renderMarkdown: renderMarkdown,
  };
})();
