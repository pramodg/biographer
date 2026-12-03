/**
 * Interactive Book, Chronological Timeline, FTS5 Search & Highlight controller (M7-book-memory-settings).
 */

import {
  compileBook,
  createAnnotation,
  diffRevisions,
  expandChapter,
  exportBook,
  getAudioStreamUrl,
  getChapterDetail,
  getChapterProvenance,
  getTimeline,
  listChapters,
  listRevisions,
  restoreRevision,
  searchStories,
  updateAnnotation,
  uploadAudio,
} from "./api.js";
import { createAudioController } from "./audio.js";
import {
  PROVENANCE_LABELS,
  formatAnnotationStatusLabel,
  formatEraLabel,
  formatFriendlyError,
  formatIntentLabel,
  formatProvenanceSourceLabel,
  formatTimestampUtc,
  getSpeechLangForMode,
  t,
} from "./ui_labels.js";

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) {
    node.className = className;
  }
  if (text !== undefined && text !== null) {
    node.textContent = String(text);
  }
  return node;
}

function setI18n(node, key, vars = null) {
  if (!node) {
    return node;
  }
  node.dataset.i18n = key;
  if (vars && typeof vars === "object") {
    node.dataset.i18nVars = JSON.stringify(vars);
  } else {
    delete node.dataset.i18nVars;
  }
  node.textContent = t(key, vars);
  return node;
}

function setI18nPlaceholder(node, key) {
  if (!node) {
    return node;
  }
  node.dataset.i18nPlaceholder = key;
  node.placeholder = t(key);
  return node;
}

function setI18nAriaLabel(node, key) {
  if (!node) {
    return node;
  }
  node.dataset.i18nAriaLabel = key;
  node.setAttribute("aria-label", t(key));
  return node;
}

function updateBadgeLabelKeepingSrOnly(badgeEl, visibleText) {
  if (!badgeEl) {
    return;
  }
  const firstNode = badgeEl.firstChild;
  if (firstNode && firstNode.nodeType === Node.TEXT_NODE) {
    firstNode.nodeValue = String(visibleText);
  } else {
    badgeEl.insertBefore(document.createTextNode(String(visibleText)), firstNode || null);
  }
}

/**
 * Render prose strictly using DOM Text nodes and <mark> elements (INV-1, NI-001).
 * Offsets are Unicode code-point indices matching `[...str]` in JS and `len(str)` in Python.
 */
export function renderHighlightedText(container, text, annotations = [], onMarkClick = null) {
  const nfcText = String(text || "").normalize("NFC");
  const chars = [...nfcText];
  const totalLen = chars.length;
  container.replaceChildren();

  if (totalLen === 0) {
    return;
  }

  const validAnns = [];
  const boundarySet = new Set([0, totalLen]);

  for (const ann of annotations || []) {
    if (!ann) {
      continue;
    }
    const start = Math.max(0, Math.min(totalLen, Number(ann.start_offset)));
    const end = Math.max(0, Math.min(totalLen, Number(ann.end_offset)));
    if (Number.isFinite(start) && Number.isFinite(end) && end > start) {
      validAnns.push({ ...ann, start_offset: start, end_offset: end });
      boundarySet.add(start);
      boundarySet.add(end);
    }
  }

  if (validAnns.length === 0) {
    container.appendChild(document.createTextNode(nfcText));
    return;
  }

  const boundaries = Array.from(boundarySet).sort((a, b) => a - b);
  for (let i = 0; i < boundaries.length - 1; i += 1) {
    const segStart = boundaries[i];
    const segEnd = boundaries[i + 1];
    if (segEnd <= segStart) {
      continue;
    }
    const sliceText = chars.slice(segStart, segEnd).join("");
    const covering = validAnns.filter(
      (a) => a.start_offset <= segStart && a.end_offset >= segEnd
    );
    if (covering.length > 0) {
      const primary = covering.find((a) => a.status === "pending") || covering[0];
      const mark = document.createElement("mark");
      mark.className =
        primary.status === "applied"
          ? "story-highlight mark--applied"
          : "story-highlight";
      if (primary.id) {
        mark.dataset.annotationId = String(primary.id);
      }
      mark.title = primary.note_text
        ? `${primary.intent}: ${primary.note_text}`
        : `${primary.intent} (audio feedback)`;
      mark.appendChild(document.createTextNode(sliceText));
      if (typeof onMarkClick === "function") {
        mark.addEventListener("click", (evt) => {
          evt.stopPropagation();
          onMarkClick(primary);
        });
      }
      container.appendChild(mark);
    } else {
      container.appendChild(document.createTextNode(sliceText));
    }
  }
}

function offsetWithinParagraph(paraEl, targetNode, targetOffset) {
  let cpCount = 0;
  let found = false;

  function walkAll(node) {
    if (node.nodeType === Node.TEXT_NODE) {
      cpCount += [...(node.nodeValue || "")].length;
      return;
    }
    for (const child of node.childNodes) {
      walkAll(child);
    }
  }

  function walk(node) {
    if (found) {
      return;
    }
    if (node === targetNode && node.nodeType !== Node.TEXT_NODE) {
      const limit = Math.min(targetOffset, node.childNodes.length);
      for (let i = 0; i < limit; i += 1) {
        walkAll(node.childNodes[i]);
      }
      found = true;
      return;
    }
    if (node.nodeType === Node.TEXT_NODE) {
      const val = node.nodeValue || "";
      if (node === targetNode) {
        cpCount += [...val.slice(0, targetOffset)].length;
        found = true;
        return;
      }
      cpCount += [...val].length;
      return;
    }
    for (const child of node.childNodes) {
      walk(child);
      if (found) {
        return;
      }
    }
  }

  walk(paraEl);
  return found ? cpCount : null;
}

function renderBracketedSnippet(container, snippetText) {
  container.replaceChildren();
  const text = String(snippetText || "");
  let cursor = 0;
  while (cursor < text.length) {
    const openIdx = text.indexOf("[", cursor);
    if (openIdx === -1) {
      container.appendChild(document.createTextNode(text.slice(cursor)));
      break;
    }
    const closeIdx = text.indexOf("]", openIdx + 1);
    if (closeIdx === -1) {
      container.appendChild(document.createTextNode(text.slice(cursor)));
      break;
    }
    if (openIdx > cursor) {
      container.appendChild(document.createTextNode(text.slice(cursor, openIdx)));
    }
    const mark = document.createElement("mark");
    mark.className = "story-highlight";
    mark.appendChild(document.createTextNode(text.slice(openIdx + 1, closeIdx)));
    container.appendChild(mark);
    cursor = closeIdx + 1;
  }
}

function renderProvenanceSources(drawerEl, sources) {
  drawerEl.setAttribute("data-user-content", "true");
  drawerEl.replaceChildren();
  const list = Array.isArray(sources) ? sources : [];
  if (list.length === 0) {
    const emptyP = el("p", "muted-text", PROVENANCE_LABELS.no_sources);
    emptyP.dataset.provEmpty = "1";
    drawerEl.appendChild(emptyP);
    return;
  }
  for (const rec of list) {
    const item = el("div", "provenance-source-item");
    const meta = el("div", "provenance-meta");
    const kindBadge = el(
      "span",
      "badge badge-sage",
      formatProvenanceSourceLabel(rec.source_kind)
    );
    kindBadge.dataset.sourceKind = String(rec.source_kind || "");
    meta.appendChild(kindBadge);
    if (rec.session_number !== null && rec.session_number !== undefined) {
      const sessText = rec.session_title
        ? `Session ${rec.session_number}: ${rec.session_title}`
        : `Session ${rec.session_number}`;
      meta.appendChild(el("span", "badge", sessText));
    }
    if (rec.turn_index !== null && rec.turn_index !== undefined) {
      meta.appendChild(el("span", "badge badge-muted", `Turn ${rec.turn_index}`));
    }
    if (rec.log_seq !== null && rec.log_seq !== undefined) {
      meta.appendChild(el("span", "badge badge-muted", `Log #${rec.log_seq}`));
    }
    meta.appendChild(
      el(
        "span",
        "badge badge-muted",
        formatTimestampUtc(rec.source_timestamp || rec.created_at, rec.source_timestamp_ms)
      )
    );
    if (typeof rec.session_offset_ms === "number" && Number.isFinite(rec.session_offset_ms)) {
      const sec = Math.max(0, Math.round(rec.session_offset_ms / 1000));
      meta.appendChild(el("span", "badge badge-muted", `+${sec}s`));
    }
    item.appendChild(meta);

    if (rec.source_quote && String(rec.source_quote).trim()) {
      const qEl = el("blockquote", "provenance-quote", String(rec.source_quote).trim());
      qEl.setAttribute("data-user-content", "true");
      item.appendChild(qEl);
    }
    if (rec.audio_playback_url) {
      const audioBox = el("div", "provenance-audio");
      const audioEl = document.createElement("audio");
      audioEl.controls = true;
      audioEl.preload = "metadata";
      audioEl.src = rec.audio_playback_url;
      audioBox.appendChild(audioEl);
      item.appendChild(audioBox);
    }
    drawerEl.appendChild(item);
  }
}

export function mountBookView(container, state) {
  const audioCtrl = createAudioController();
  let subTab = "chapters";
  let chapters = [];
  let activeChapterId = null;
  let activeDetail = null;
  let revisions = [];
  let timelineEntries = [];
  let searchHits = null;
  let pendingSelection = null; // { start_offset, end_offset, selected_quote, prefix_context, suffix_context }
  let pendingAnnAudio = null; // { id, playback_url }
  let activeDiff = null;
  let lastExport = null;
  let isBookListening = false;
  let isAnnRecording = false;
  let loadEpoch = 0;
  const chapterProvenanceCache = new Map();
  const chapterProvenanceInFlight = new Map();

  function notifyKey(key, vars = null, isError = false) {
    if (typeof state.notifyStatusKey === "function") {
      state.notifyStatusKey(key, vars, isError);
    } else {
      state.notifyStatus(t(key, vars), isError);
    }
  }

  async function fetchChapterProvenanceCached(chapterId, revisionId, version) {
    const cacheKey = `${chapterId}:${revisionId}`;
    if (chapterProvenanceCache.has(cacheKey)) {
      return chapterProvenanceCache.get(cacheKey);
    }
    if (chapterProvenanceInFlight.has(cacheKey)) {
      return chapterProvenanceInFlight.get(cacheKey);
    }
    const req = getChapterProvenance(chapterId, { version })
      .then((res) => {
        chapterProvenanceCache.set(cacheKey, res);
        chapterProvenanceInFlight.delete(cacheKey);
        return res;
      })
      .catch((err) => {
        chapterProvenanceInFlight.delete(cacheKey);
        throw err;
      });
    chapterProvenanceInFlight.set(cacheKey, req);
    return req;
  }

  container.replaceChildren();

  // Slim Top Toolbar: Chapter Select, Sub-tabs, Compile/Export, Search
  const toolbar = el("div", "book-toolbar");

  const topToolbarRow = el("div", "book-toolbar-row");
  const chapterSelLabel = el("label", "sr-only");
  chapterSelLabel.htmlFor = "chapter-select";
  setI18n(chapterSelLabel, "book.chapterSelectLabel");

  const chapterSelect = el("select");
  chapterSelect.id = "chapter-select";
  chapterSelect.setAttribute("data-user-content", "true");
  setI18nAriaLabel(chapterSelect, "book.chapterSelectAria");
  chapterSelect.addEventListener("change", () => {
    const val = chapterSelect.value;
    if (val) {
      void loadChapter(val);
    }
  });

  const subtabBar = el("div", "subtab-bar");
  const chaptersSubBtn = el("button", "subtab-btn active");
  chaptersSubBtn.id = "subtab-chapters-btn";
  chaptersSubBtn.type = "button";
  setI18n(chaptersSubBtn, "book.subtabChapters");

  const timelineSubBtn = el("button", "subtab-btn");
  timelineSubBtn.id = "subtab-timeline-btn";
  timelineSubBtn.type = "button";
  setI18n(timelineSubBtn, "book.subtabTimeline");

  subtabBar.appendChild(chaptersSubBtn);
  subtabBar.appendChild(timelineSubBtn);

  const leftTools = el("div", "form-actions");
  const compileBtn = el("button", "btn-primary btn-sm");
  compileBtn.id = "compile-book-btn";
  compileBtn.type = "button";
  setI18n(compileBtn, "book.compileBtn");

  const exportMdBtn = el("button", "btn-secondary btn-sm");
  exportMdBtn.id = "export-md-btn";
  exportMdBtn.type = "button";
  setI18n(exportMdBtn, "book.exportMdBtn");

  const exportJsonBtn = el("button", "btn-secondary btn-sm");
  exportJsonBtn.id = "export-json-btn";
  exportJsonBtn.type = "button";
  setI18n(exportJsonBtn, "book.exportJsonBtn");

  leftTools.appendChild(compileBtn);
  leftTools.appendChild(exportMdBtn);
  leftTools.appendChild(exportJsonBtn);

  topToolbarRow.appendChild(chapterSelLabel);
  topToolbarRow.appendChild(chapterSelect);
  topToolbarRow.appendChild(subtabBar);
  topToolbarRow.appendChild(leftTools);

  const searchToolbarRow = el("div", "book-toolbar-row");
  const searchForm = el("form", "search-bar");
  searchForm.id = "book-search-form";
  const searchInput = el("input");
  searchInput.id = "book-search-input";
  searchInput.type = "search";
  setI18nAriaLabel(searchInput, "book.searchAria");
  setI18nPlaceholder(searchInput, "book.searchPlaceholder");

  const searchBtn = el("button", "btn-secondary btn-sm");
  searchBtn.id = "book-search-btn";
  searchBtn.type = "submit";
  setI18n(searchBtn, "book.searchBtn");

  const searchClearBtn = el("button", "btn-ghost btn-sm hidden");
  searchClearBtn.id = "book-search-clear-btn";
  searchClearBtn.type = "button";
  setI18n(searchClearBtn, "book.clearBtn");

  searchForm.appendChild(searchInput);
  searchForm.appendChild(searchBtn);
  searchForm.appendChild(searchClearBtn);
  searchToolbarRow.appendChild(searchForm);

  toolbar.appendChild(topToolbarRow);
  toolbar.appendChild(searchToolbarRow);
  container.appendChild(toolbar);

  // Search results & Export preview panels
  const searchPanel = el("section", "card hidden");
  searchPanel.id = "search-results-panel";
  searchPanel.setAttribute("data-user-content", "true");
  searchPanel.style.marginBottom = "1rem";
  container.appendChild(searchPanel);

  const exportPanel = el("section", "card hidden");
  exportPanel.id = "book-export-panel";
  exportPanel.style.marginBottom = "1rem";
  container.appendChild(exportPanel);

  // Chapters View Container (single-column centered reader, zero sidebar)
  const chaptersView = el("div");
  chaptersView.id = "book-chapters-view";

  const chapterMain = el("div");
  chapterMain.id = "chapter-reader-main";
  chaptersView.appendChild(chapterMain);
  container.appendChild(chaptersView);

  // Timeline View Container
  const timelineView = el("div", "hidden");
  timelineView.id = "book-timeline-view";
  container.appendChild(timelineView);

  function resetListenState() {
    isBookListening = false;
    const listenBtn = document.getElementById("book-listen-btn");
    if (listenBtn) {
      listenBtn.textContent = t("book.listenBtn");
      listenBtn.classList.remove("btn-recording");
      listenBtn.setAttribute("aria-pressed", "false");
    }
    const proseEl = document.getElementById("chapter-prose");
    if (proseEl) {
      for (const block of proseEl.querySelectorAll(".chapter-para-block.is-speaking")) {
        block.classList.remove("is-speaking");
      }
    }
  }

  function setSubTab(nextSubTab) {
    subTab = nextSubTab;
    chaptersSubBtn.classList.toggle("active", subTab === "chapters");
    timelineSubBtn.classList.toggle("active", subTab === "timeline");
    chaptersView.classList.toggle("hidden", subTab !== "chapters");
    timelineView.classList.toggle("hidden", subTab !== "timeline");
  }

  function formatChapterOptionText(ch) {
    return `${ch.title} (${formatEraLabel(ch.era)} — v${ch.current_version})`;
  }

  function renderChapterSelect() {
    if (chapters.length === 0) {
      const existing = chapterSelect.options;
      if (existing.length === 1 && existing[0].value === "") {
        existing[0].textContent = t("book.noChaptersOption");
        return;
      }
      chapterSelect.replaceChildren();
      const emptyOpt = el("option", null, t("book.noChaptersOption"));
      emptyOpt.value = "";
      chapterSelect.appendChild(emptyOpt);
      return;
    }

    const existingOpts = Array.from(chapterSelect.options);
    const sameOrder =
      existingOpts.length === chapters.length &&
      existingOpts.every((opt, idx) => opt.value === chapters[idx].id);

    if (sameOrder) {
      chapters.forEach((ch, idx) => {
        existingOpts[idx].textContent = formatChapterOptionText(ch);
        existingOpts[idx].selected = ch.id === activeChapterId;
      });
      return;
    }

    chapterSelect.replaceChildren();
    for (const ch of chapters) {
      const opt = el("option", null, formatChapterOptionText(ch));
      opt.value = ch.id;
      opt.dataset.chapterId = ch.id;
      if (ch.id === activeChapterId) {
        opt.selected = true;
      }
      chapterSelect.appendChild(opt);
    }
  }

  function renderSearchPanel() {
    searchPanel.replaceChildren();
    if (!searchHits) {
      searchPanel.classList.add("hidden");
      searchClearBtn.classList.add("hidden");
      return;
    }
    searchPanel.classList.remove("hidden");
    searchClearBtn.classList.remove("hidden");

    const hdr = el("div", "section-header");
    const titleEl = el(
      "h3",
      null,
      t("book.searchResultsTitle", {
        query: searchHits.query,
        count: searchHits.hits.length,
      })
    );
    titleEl.dataset.searchHeader = "1";
    hdr.appendChild(titleEl);
    searchPanel.appendChild(hdr);

    if (searchHits.hits.length === 0) {
      const emptyP = el("p", "muted-text");
      setI18n(emptyP, "book.noMatchingStories");
      searchPanel.appendChild(emptyP);
      return;
    }

    const stack = el("div", "list-stack");
    for (const hit of searchHits.hits) {
      const card = el("div", "card-white");
      const top = el("div", "section-header");
      const hitTitle = el("strong", null, hit.entry.title);
      hitTitle.setAttribute("data-user-content", "true");
      top.appendChild(hitTitle);

      const metaPills = el("div", "pill-list");
      const eraBadge = el("span", "badge", formatEraLabel(hit.entry.era));
      eraBadge.dataset.era = String(hit.entry.era || "");
      metaPills.appendChild(eraBadge);

      if (hit.entry.chapter_id) {
        const jumpBtn = el("button", "btn-ghost btn-sm");
        jumpBtn.type = "button";
        setI18n(jumpBtn, "book.openChapterBtn");
        jumpBtn.addEventListener("click", () => {
          setSubTab("chapters");
          void loadChapter(hit.entry.chapter_id);
        });
        metaPills.appendChild(jumpBtn);
      }
      top.appendChild(metaPills);
      card.appendChild(top);

      const snip = el("p", "muted-text");
      snip.setAttribute("data-user-content", "true");
      snip.style.margin = "0.25rem 0 0";
      renderBracketedSnippet(snip, hit.snippet);
      card.appendChild(snip);
      stack.appendChild(card);
    }
    searchPanel.appendChild(stack);
  }

  function renderExportPanel() {
    exportPanel.replaceChildren();
    if (!lastExport) {
      exportPanel.classList.add("hidden");
      return;
    }
    exportPanel.classList.remove("hidden");
    const hdr = el("div", "section-header");
    const expTitle = el(
      "h3",
      null,
      t("book.exportedTitle", {
        format: lastExport.format.toUpperCase(),
        filename: lastExport.filename,
      })
    );
    expTitle.dataset.exportTitle = "1";
    hdr.appendChild(expTitle);

    const closeBtn = el("button", "btn-ghost btn-sm");
    closeBtn.type = "button";
    setI18n(closeBtn, "book.dismissBtn");
    closeBtn.addEventListener("click", () => {
      lastExport = null;
      renderExportPanel();
    });
    hdr.appendChild(closeBtn);
    exportPanel.appendChild(hdr);

    const pre = el("pre", "diff-box");
    pre.id = "book-export-preview";
    pre.setAttribute("data-user-content", "true");
    pre.textContent = lastExport.content;
    exportPanel.appendChild(pre);
  }

  function applySelectionRange(nfcContent, startOffset, endOffset) {
    const contentChars = [...nfcContent];
    const safeStart = Math.max(0, Math.min(contentChars.length, startOffset));
    const safeEnd = Math.max(safeStart, Math.min(contentChars.length, endOffset));
    if (safeEnd <= safeStart) {
      return;
    }
    const selectedQuote = contentChars.slice(safeStart, safeEnd).join("");
    if (!selectedQuote.trim()) {
      return;
    }
    pendingSelection = {
      start_offset: safeStart,
      end_offset: safeEnd,
      selected_quote: selectedQuote,
      prefix_context: contentChars.slice(Math.max(0, safeStart - 24), safeStart).join(""),
      suffix_context: contentChars
        .slice(safeEnd, Math.min(contentChars.length, safeEnd + 24))
        .join(""),
    };

    const previewEl = document.getElementById("highlight-quote-preview");
    const offsetEl = document.getElementById("highlight-offset-badge");
    if (previewEl) {
      previewEl.textContent = selectedQuote;
    }
    if (offsetEl) {
      offsetEl.textContent = t("book.offsetSelected", { start: safeStart, end: safeEnd });
    }
  }

  function captureSelectionFromProse(proseEl, nfcContent) {
    const sel = window.getSelection ? window.getSelection() : null;
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
      return;
    }
    const range = sel.getRangeAt(0);
    if (!proseEl.contains(range.startContainer) || !proseEl.contains(range.endContainer)) {
      return;
    }

    const startElem =
      range.startContainer.nodeType === Node.TEXT_NODE
        ? range.startContainer.parentElement
        : range.startContainer;
    const endElem =
      range.endContainer.nodeType === Node.TEXT_NODE
        ? range.endContainer.parentElement
        : range.endContainer;
    const startPara = startElem ? startElem.closest(".chapter-para") : null;
    const endPara = endElem ? endElem.closest(".chapter-para") : null;
    if (!startPara || !endPara) {
      return;
    }

    const startLocal = offsetWithinParagraph(startPara, range.startContainer, range.startOffset);
    const endLocal = offsetWithinParagraph(endPara, range.endContainer, range.endOffset);
    if (startLocal === null || endLocal === null) {
      return;
    }

    let startOffset = Number(startPara.dataset.cpStart) + startLocal;
    let endOffset = Number(endPara.dataset.cpStart) + endLocal;
    if (endOffset < startOffset) {
      [startOffset, endOffset] = [endOffset, startOffset];
    }
    applySelectionRange(nfcContent, startOffset, endOffset);
  }

  function resolvePreferredSpeechLang(nfcContent) {
    if (/[\u0900-\u097F]/.test(nfcContent)) {
      return "hi-IN";
    }
    const activeProfile = (state.profiles || []).find((p) => p.id === state.profileId);
    return getSpeechLangForMode(activeProfile?.preferred_language);
  }

  function renderChapterDetail() {
    resetListenState();
    chapterMain.replaceChildren();
    if (!activeDetail) {
      const emptyCard = el("div", "book-reader-sheet");
      const emptyP = el("p", "muted-text");
      setI18n(emptyP, "book.noChaptersBody");
      emptyCard.appendChild(emptyP);
      chapterMain.appendChild(emptyCard);
      return;
    }

    const { chapter, revision, annotations, story_entries: storyEntries } = activeDetail;
    const nfcContent = String(revision.content || "").normalize("NFC");

    // 1. Primary Reading Surface (.book-reader-sheet): 1-line header + #chapter-prose immediately above the fold
    const readerSheet = el("section", "book-reader-sheet");

    const readerHeader = el("div", "book-reader-header");
    const titleCluster = el("div", "form-actions");
    const titleH2 = el("h2", null, chapter.title);
    titleH2.id = "chapter-title";
    titleH2.setAttribute("data-user-content", "true");
    titleH2.style.margin = "0";
    titleCluster.appendChild(titleH2);

    const versionBadge = el("span", "badge badge-sage");
    versionBadge.id = "chapter-version-badge";
    setI18n(versionBadge, "book.currentVersionBadge", { version: chapter.current_version });
    titleCluster.appendChild(versionBadge);

    const headerActions = el("div", "form-actions");
    const listenBtn = el("button", "btn-primary btn-sm");
    listenBtn.id = "book-listen-btn";
    listenBtn.type = "button";
    listenBtn.setAttribute("aria-pressed", "false");
    listenBtn.textContent = t("book.listenBtn");

    const exploreChapterBtn = el("button", "btn-secondary btn-sm");
    exploreChapterBtn.id = "explore-chapter-btn";
    exploreChapterBtn.type = "button";
    setI18n(exploreChapterBtn, "book.exploreChapterBtn");
    exploreChapterBtn.addEventListener("click", () => {
      if (typeof state.openFocusedInterview === "function") {
        void state.openFocusedInterview({ focusChapterId: chapter.id });
      }
    });

    headerActions.appendChild(listenBtn);
    headerActions.appendChild(exploreChapterBtn);
    readerHeader.appendChild(titleCluster);
    readerHeader.appendChild(headerActions);
    readerSheet.appendChild(readerHeader);

    // Chapter Prose with DOM Text-node <mark> rendering & whisper-quiet hairline paragraph pills
    const proseEl = el("article", "chapter-prose");
    proseEl.id = "chapter-prose";
    proseEl.setAttribute("data-user-content", "true");
    proseEl.dataset.revisionId = revision.id;

    const fullChars = [...nfcContent];
    const revisionAnns = (annotations || []).filter((a) => {
      if (!a || a.status === "dismissed") {
        return false;
      }
      if (a.chapter_revision_id === revision.id) {
        return true;
      }
      if (a.status === "applied") {
        const start = Number(a.start_offset);
        const end = Number(a.end_offset);
        if (
          Number.isFinite(start) &&
          Number.isFinite(end) &&
          start >= 0 &&
          end > start &&
          end <= fullChars.length
        ) {
          return (
            fullChars.slice(start, end).join("") ===
            String(a.selected_quote || "").normalize("NFC")
          );
        }
      }
      return false;
    });

    const paragraphs = nfcContent.split("\n\n");
    const speakSegments = [];
    let cpCursor = 0;

    for (const paraText of paragraphs) {
      const paraLen = [...paraText].length;
      const paraStart = cpCursor;
      const paraEnd = cpCursor + paraLen;

      const blockEl = el("div", "chapter-para-block");
      const pEl = el("p", "chapter-para");
      pEl.dataset.cpStart = String(paraStart);
      pEl.dataset.cpEnd = String(paraEnd);

      const localAnns = revisionAnns
        .filter((a) => a.end_offset > paraStart && a.start_offset < paraEnd)
        .map((a) => ({
          ...a,
          start_offset: Math.max(0, a.start_offset - paraStart),
          end_offset: Math.min(paraLen, a.end_offset - paraStart),
        }));

      renderHighlightedText(pEl, paraText, localAnns, (clickedAnn) => {
        const card = document.querySelector(
          `#annotations-list [data-annotation-id="${clickedAnn.id}"]`
        );
        if (card && typeof card.scrollIntoView === "function") {
          card.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
      });

      blockEl.appendChild(pEl);

      if (paraText.trim().length > 0) {
        const segIdx = speakSegments.length;
        speakSegments.push(paraText.trim());
        blockEl.dataset.speakIdx = String(segIdx);
        blockEl.dataset.paraIndex = String(segIdx);

        const actionsRow = el("div", "para-actions");
        const commentBtn = el("button", "para-action-pill para-comment-btn");
        commentBtn.type = "button";
        setI18n(commentBtn, "book.paraCommentBtn");
        setI18nAriaLabel(commentBtn, "book.paraCommentAria");
        commentBtn.addEventListener("click", () => {
          applySelectionRange(nfcContent, paraStart, paraEnd);
          const composerEl = document.getElementById("annotation-composer");
          if (composerEl && typeof composerEl.scrollIntoView === "function") {
            composerEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
          }
          const noteEl = document.getElementById("annotation-note-input");
          if (noteEl && typeof noteEl.focus === "function") {
            noteEl.focus();
          }
        });
        actionsRow.appendChild(commentBtn);

        const paraProvDetails = el("details", "provenance-details");
        paraProvDetails.dataset.paraIndex = String(segIdx);
        const paraProvSummary = el("summary", null, PROVENANCE_LABELS.summary_toggle);
        const paraProvDrawer = el("div", "provenance-drawer");
        paraProvDrawer.setAttribute("data-user-content", "true");
        paraProvDetails.appendChild(paraProvSummary);
        paraProvDetails.appendChild(paraProvDrawer);

        let paraProvRendered = false;
        paraProvDetails.addEventListener("toggle", async () => {
          if (!paraProvDetails.open || paraProvRendered) {
            return;
          }
          paraProvDrawer.replaceChildren(el("p", "muted-text", t("interview.loading")));
          try {
            const prov = await fetchChapterProvenanceCached(
              chapter.id,
              revision.id,
              revision.version
            );
            if (!paraProvDetails.isConnected || activeDetail?.revision?.id !== revision.id) {
              return;
            }
            paraProvRendered = true;
            const paraMatch = (prov?.paragraphs || []).find(
              (p) => p.paragraph_index === segIdx
            );
            renderProvenanceSources(paraProvDrawer, paraMatch?.sources || []);
          } catch (err) {
            if (!paraProvDetails.isConnected) {
              return;
            }
            paraProvDrawer.replaceChildren(
              el("p", "muted-text", formatFriendlyError(err?.code, err?.message))
            );
          }
        });
        actionsRow.appendChild(paraProvDetails);

        blockEl.appendChild(actionsRow);
      }

      proseEl.appendChild(blockEl);
      cpCursor = paraEnd + 2;
    }

    listenBtn.addEventListener("click", () => {
      if (isBookListening) {
        if (typeof audioCtrl.stopAllAudio === "function") {
          audioCtrl.stopAllAudio();
        }
        resetListenState();
        notifyKey("book.statusListenStopped");
        return;
      }
      if (speakSegments.length === 0) {
        notifyKey("book.statusNoText");
        return;
      }
      isBookListening = true;
      listenBtn.textContent = t("book.stopListenBtn");
      listenBtn.classList.add("btn-recording");
      listenBtn.setAttribute("aria-pressed", "true");

      const langHint = resolvePreferredSpeechLang(nfcContent);
      const started =
        typeof audioCtrl.speakQueue === "function"
          ? audioCtrl.speakQueue(
              speakSegments,
              { lang: langHint, rate: 0.92 },
              {
                onSegmentStart(idx) {
                  const blocks = proseEl.querySelectorAll(".chapter-para-block[data-speak-idx]");
                  for (const blk of blocks) {
                    blk.classList.toggle("is-speaking", Number(blk.dataset.speakIdx) === idx);
                  }
                },
                onComplete() {
                  resetListenState();
                  notifyKey("book.statusListenFinished");
                },
                onCancel() {
                  resetListenState();
                },
                onError() {
                  resetListenState();
                  notifyKey("book.statusTtsUnavailable");
                },
              }
            )
          : false;

      if (!started) {
        resetListenState();
        notifyKey("book.statusTtsUnavailable");
      }
    });

    proseEl.addEventListener("mouseup", () => {
      captureSelectionFromProse(proseEl, nfcContent);
    });
    proseEl.addEventListener("keyup", () => {
      captureSelectionFromProse(proseEl, nfcContent);
    });

    readerSheet.appendChild(proseEl);
    chapterMain.appendChild(readerSheet);

    // 2. Revisions, Diff, Restore & Chapter Provenance (placed cleanly BELOW #chapter-prose)
    const revProvCard = el("div", "card");
    revProvCard.style.marginBottom = "1rem";

    const metaRow = el("div", "pill-list");
    metaRow.style.marginBottom = "0.65rem";
    const eraChip = el("span", "badge", formatEraLabel(chapter.era));
    eraChip.dataset.era = String(chapter.era || "");
    metaRow.appendChild(eraChip);
    const revSummaryChip = el("span", "badge badge-muted", revision.change_summary);
    revSummaryChip.setAttribute("data-user-content", "true");
    metaRow.appendChild(revSummaryChip);
    revProvCard.appendChild(metaRow);

    const revRow = el("div", "form-actions");
    const revSelect = el("select");
    revSelect.id = "revision-select";
    revSelect.setAttribute("data-user-content", "true");
    setI18nAriaLabel(revSelect, "book.revisionSelectAria");
    for (const rev of revisions) {
      const opt = el("option", null, `v${rev.version} — ${rev.change_summary}`);
      opt.value = String(rev.version);
      if (rev.version === 1 && chapter.current_version > 1) {
        opt.selected = true;
      } else if (rev.version === chapter.current_version && chapter.current_version === 1) {
        opt.selected = true;
      }
      revSelect.appendChild(opt);
    }

    const diffBtn = el("button", "btn-ghost btn-sm");
    diffBtn.id = "diff-revisions-btn";
    diffBtn.type = "button";
    setI18n(diffBtn, "book.diffBtn");

    const restoreBtn = el("button", "btn-ghost btn-sm");
    restoreBtn.id = "restore-revision-btn";
    restoreBtn.type = "button";
    setI18n(restoreBtn, "book.restoreBtn");

    const diffContainer = el("div", "hidden");
    diffContainer.id = "revision-diff-container";
    diffContainer.style.marginTop = "0.75rem";

    function renderDiffBox() {
      diffContainer.replaceChildren();
      if (!activeDiff) {
        diffContainer.classList.add("hidden");
        return;
      }
      diffContainer.classList.remove("hidden");
      const diffHdr = el(
        "div",
        "muted-text",
        t("book.diffHeading", {
          from: activeDiff.from_version,
          to: activeDiff.to_version,
          added: activeDiff.added_lines,
          removed: activeDiff.removed_lines,
        })
      );
      diffHdr.dataset.diffHeading = "1";
      diffContainer.appendChild(diffHdr);

      const box = el("div", "diff-box");
      box.id = "revision-diff-box";
      box.setAttribute("data-user-content", "true");
      if (!activeDiff.unified_diff || activeDiff.unified_diff.length === 0) {
        const emptyDiffLine = el("div", "diff-line");
        setI18n(emptyDiffLine, "book.diffEmpty");
        box.appendChild(emptyDiffLine);
      } else {
        for (const line of activeDiff.unified_diff) {
          let cls = "diff-line";
          if (line.startsWith("+") && !line.startsWith("+++")) {
            cls += " diff-add";
          } else if (line.startsWith("-") && !line.startsWith("---")) {
            cls += " diff-del";
          } else if (line.startsWith("@@")) {
            cls += " diff-hunk";
          }
          box.appendChild(el("div", cls, line));
        }
      }
      diffContainer.appendChild(box);
    }

    diffBtn.addEventListener("click", async () => {
      const fromVer = Number(revSelect.value || 1);
      const toVer = chapter.current_version;
      try {
        activeDiff = await diffRevisions(chapter.id, fromVer, toVer);
        renderDiffBox();
      } catch (err) {
        state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
      }
    });

    restoreBtn.addEventListener("click", async () => {
      loadEpoch += 1;
      const opEpoch = loadEpoch;
      const targetVer = Number(revSelect.value || 1);
      try {
        const restored = await restoreRevision(chapter.id, targetVer, {
          expected_version: chapter.current_version,
          reason: `Restored v${targetVer} from Book UI`,
        });
        if (opEpoch !== loadEpoch) {
          return;
        }
        activeDetail = restored;
        pendingSelection = null;
        activeDiff = null;
        await reloadAfterChapterChange(chapter.id, opEpoch);
        if (opEpoch === loadEpoch) {
          notifyKey("book.statusRestored", {
            target: targetVer,
            current: activeDetail.chapter.current_version,
          });
        }
      } catch (err) {
        if (opEpoch === loadEpoch) {
          state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
        }
      }
    });

    revRow.appendChild(revSelect);
    revRow.appendChild(diffBtn);
    revRow.appendChild(restoreBtn);
    revProvCard.appendChild(revRow);
    revProvCard.appendChild(diffContainer);
    if (activeDiff) {
      renderDiffBox();
    }

    const chapterProvDetails = el("details", "provenance-details");
    chapterProvDetails.id = "chapter-provenance-details";
    const chapterProvSummary = el("summary", null, PROVENANCE_LABELS.summary_toggle);
    const chapterProvDrawer = el("div", "provenance-drawer");
    chapterProvDrawer.setAttribute("data-user-content", "true");
    chapterProvDetails.appendChild(chapterProvSummary);
    chapterProvDetails.appendChild(chapterProvDrawer);
    let chapterProvRendered = false;
    chapterProvDetails.addEventListener("toggle", async () => {
      if (!chapterProvDetails.open || chapterProvRendered) {
        return;
      }
      chapterProvDrawer.replaceChildren(el("p", "muted-text", t("interview.loading")));
      try {
        const prov = await fetchChapterProvenanceCached(
          chapter.id,
          revision.id,
          revision.version
        );
        if (!chapterProvDetails.isConnected || activeDetail?.revision?.id !== revision.id) {
          return;
        }
        chapterProvRendered = true;
        const combined = [
          ...(prov?.revision_sources || []),
          ...(prov?.story_entry_sources || []),
        ];
        renderProvenanceSources(chapterProvDrawer, combined);
      } catch (err) {
        if (!chapterProvDetails.isConnected) {
          return;
        }
        chapterProvDrawer.replaceChildren(
          el("p", "muted-text", formatFriendlyError(err?.code, err?.message))
        );
      }
    });
    revProvCard.appendChild(chapterProvDetails);
    chapterMain.appendChild(revProvCard);

    // 3. Highlight & Feedback Composer
    const composerCard = el("form", "card");
    composerCard.id = "annotation-composer";
    composerCard.style.marginBottom = "1rem";

    const compHdr = el("div", "section-header");
    const compTitle = el("h3");
    setI18n(compTitle, "book.annComposerTitle");
    compHdr.appendChild(compTitle);

    const offsetBadge = el(
      "span",
      "badge badge-muted",
      pendingSelection
        ? t("book.offsetSelected", {
            start: pendingSelection.start_offset,
            end: pendingSelection.end_offset,
          })
        : t("book.offsetPrompt")
    );
    offsetBadge.id = "highlight-offset-badge";
    compHdr.appendChild(offsetBadge);
    composerCard.appendChild(compHdr);

    const quotePreview = el(
      "div",
      "quote-preview",
      pendingSelection ? pendingSelection.selected_quote : t("book.quotePrompt")
    );
    quotePreview.id = "highlight-quote-preview";
    quotePreview.setAttribute("data-user-content", "true");
    quotePreview.style.marginBottom = "0.7rem";
    composerCard.appendChild(quotePreview);

    const fieldsGrid = el("div", "grid-2");
    const intentGroup = el("div", "field-group");
    const intentLabel = el("label");
    intentLabel.htmlFor = "annotation-intent";
    setI18n(intentLabel, "book.intentLabel");
    const intentSelect = el("select");
    intentSelect.id = "annotation-intent";
    for (const [val, i18nKey] of [
      ["expand", "intentOption.expand"],
      ["correct_fact", "intentOption.correct_fact"],
      ["change_tone", "intentOption.change_tone"],
      ["add_detail", "intentOption.add_detail"],
      ["praise", "intentOption.praise"],
    ]) {
      const opt = el("option");
      opt.value = val;
      setI18n(opt, i18nKey);
      intentSelect.appendChild(opt);
    }
    intentGroup.appendChild(intentLabel);
    intentGroup.appendChild(intentSelect);

    const noteGroup = el("div", "field-group");
    const noteLabel = el("label");
    noteLabel.htmlFor = "annotation-note-input";
    setI18n(noteLabel, "book.noteLabel");
    const noteInput = el("textarea");
    noteInput.id = "annotation-note-input";
    noteInput.rows = 2;
    setI18nPlaceholder(noteInput, "book.notePlaceholder");
    noteGroup.appendChild(noteLabel);
    noteGroup.appendChild(noteInput);

    fieldsGrid.appendChild(intentGroup);
    fieldsGrid.appendChild(noteGroup);
    composerCard.appendChild(fieldsGrid);

    const annAudioPreview = el("div", "audio-player-box hidden");
    annAudioPreview.id = "annotation-pending-audio";
    composerCard.appendChild(annAudioPreview);

    function renderAnnAudio() {
      annAudioPreview.replaceChildren();
      if (!pendingAnnAudio) {
        annAudioPreview.classList.add("hidden");
        return;
      }
      annAudioPreview.classList.remove("hidden");
      const readyBadge = el("span", "badge badge-sage");
      setI18n(readyBadge, "book.annAudioReady");
      annAudioPreview.appendChild(readyBadge);

      const player = document.createElement("audio");
      player.controls = true;
      player.preload = "metadata";
      player.src = pendingAnnAudio.playback_url;

      const clearBtn = el("button", "btn-ghost btn-sm");
      clearBtn.type = "button";
      setI18n(clearBtn, "book.removeAudioBtn");
      clearBtn.addEventListener("click", () => {
        pendingAnnAudio = null;
        renderAnnAudio();
      });
      annAudioPreview.appendChild(player);
      annAudioPreview.appendChild(clearBtn);
    }
    renderAnnAudio();

    const compActions = el("div", "form-actions");
    compActions.style.marginTop = "0.7rem";

    const annRecordBtn = el("button", "btn-secondary btn-sm");
    annRecordBtn.id = "annotation-record-btn";
    annRecordBtn.type = "button";
    annRecordBtn.textContent = t("book.annRecordBtn");
    if (!audioCtrl.isSupported) {
      annRecordBtn.disabled = true;
    }

    const annFileInput = el("input");
    annFileInput.id = "annotation-audio-file";
    annFileInput.type = "file";
    annFileInput.accept = "audio/webm,audio/ogg,audio/wav,audio/mp4,audio/mpeg";
    annFileInput.className = "hidden";

    const annUploadBtn = el("button", "btn-ghost btn-sm");
    annUploadBtn.id = "annotation-upload-audio-btn";
    annUploadBtn.type = "button";
    setI18n(annUploadBtn, "book.annUploadBtn");

    const saveAnnBtn = el("button", "btn-primary btn-sm");
    saveAnnBtn.id = "save-annotation-btn";
    saveAnnBtn.type = "submit";
    setI18n(saveAnnBtn, "book.saveAnnBtn");

    annRecordBtn.addEventListener("click", async () => {
      if (!state.profileId) {
        return;
      }
      try {
        if (!audioCtrl.isRecording()) {
          annRecordBtn.disabled = true;
          const recStart = await audioCtrl.startRecording({ enableSpeechCaption: false });
          if (!recStart || !recStart.recording || !audioCtrl.isRecording()) {
            isAnnRecording = audioCtrl.isRecording();
            if (!isAnnRecording) {
              annRecordBtn.textContent = t("book.annRecordBtn");
              annRecordBtn.classList.remove("btn-recording");
            }
            annRecordBtn.disabled = !audioCtrl.isSupported;
            return;
          }
          isAnnRecording = true;
          annRecordBtn.textContent = t("book.annStopRecordBtn");
          annRecordBtn.classList.add("btn-recording");
          annRecordBtn.disabled = !audioCtrl.isSupported;
        } else {
          annRecordBtn.disabled = true;
          const rec = await audioCtrl.stopRecording();
          isAnnRecording = false;
          annRecordBtn.textContent = t("book.annRecordBtn");
          annRecordBtn.classList.remove("btn-recording");
          annRecordBtn.disabled = !audioCtrl.isSupported;
          if (rec && rec.blob && rec.blob.size > 0) {
            const uploaded = await uploadAudio(
              state.profileId,
              rec.blob,
              rec.filename,
              rec.durationMs
            );
            pendingAnnAudio = {
              id: uploaded.id,
              playback_url: uploaded.playback_url || getAudioStreamUrl(uploaded.id),
            };
            renderAnnAudio();
            notifyKey("book.statusAnnAudioUploaded");
          }
        }
      } catch (err) {
        isAnnRecording = audioCtrl.isRecording();
        if (!isAnnRecording) {
          annRecordBtn.textContent = t("book.annRecordBtn");
          annRecordBtn.classList.remove("btn-recording");
        }
        annRecordBtn.disabled = !audioCtrl.isSupported;
        state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
      }
    });

    annUploadBtn.addEventListener("click", () => {
      annFileInput.click();
    });

    annFileInput.addEventListener("change", async () => {
      const file = annFileInput.files && annFileInput.files[0];
      annFileInput.value = "";
      if (!file || !state.profileId) {
        return;
      }
      try {
        const uploaded = await uploadAudio(state.profileId, file, file.name, null);
        pendingAnnAudio = {
          id: uploaded.id,
          playback_url: uploaded.playback_url || getAudioStreamUrl(uploaded.id),
        };
        renderAnnAudio();
        notifyKey("book.statusAnnAudioUploaded");
      } catch (err) {
        state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
      }
    });

    composerCard.addEventListener("submit", async (evt) => {
      evt.preventDefault();
      if (!pendingSelection) {
        notifyKey("book.statusSelectPassage", null, true);
        return;
      }
      const noteText = noteInput.value.trim();
      if (!noteText && !pendingAnnAudio) {
        notifyKey("book.statusNeedFeedback", null, true);
        return;
      }
      loadEpoch += 1;
      const opEpoch = loadEpoch;
      saveAnnBtn.disabled = true;
      try {
        await createAnnotation(chapter.id, {
          chapter_revision_id: revision.id,
          start_offset: pendingSelection.start_offset,
          end_offset: pendingSelection.end_offset,
          selected_quote: pendingSelection.selected_quote,
          prefix_context: pendingSelection.prefix_context,
          suffix_context: pendingSelection.suffix_context,
          intent: intentSelect.value,
          note_text: noteText,
          audio_id: pendingAnnAudio ? pendingAnnAudio.id : null,
        });
        if (opEpoch !== loadEpoch) {
          return;
        }
        pendingSelection = null;
        pendingAnnAudio = null;
        noteInput.value = "";
        await reloadAfterChapterChange(chapter.id, opEpoch);
        if (opEpoch === loadEpoch) {
          notifyKey("book.statusAnnSaved");
        }
      } catch (err) {
        if (opEpoch === loadEpoch) {
          state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
        }
      } finally {
        saveAnnBtn.disabled = false;
      }
    });

    compActions.appendChild(annRecordBtn);
    compActions.appendChild(annUploadBtn);
    compActions.appendChild(annFileInput);
    compActions.appendChild(saveAnnBtn);
    composerCard.appendChild(compActions);
    chapterMain.appendChild(composerCard);

    // 4. Expand Chapter Panel
    const expandCard = el("div", "card");
    expandCard.style.marginBottom = "1rem";
    const expandHdr = el("div", "section-header");
    const expandTitle = el("h3");
    setI18n(expandTitle, "book.expandTitle");
    expandHdr.appendChild(expandTitle);

    const expandBtn = el("button", "btn-primary btn-sm");
    expandBtn.id = "expand-chapter-btn";
    expandBtn.type = "button";
    setI18n(expandBtn, "book.expandBtn");
    expandHdr.appendChild(expandBtn);
    expandCard.appendChild(expandHdr);

    const expandInstrGroup = el("div", "field-group");
    const expandInstrLabel = el("label");
    expandInstrLabel.htmlFor = "expand-instruction-input";
    setI18n(expandInstrLabel, "book.expandInstrLabel");
    const expandInstr = el("input");
    expandInstr.id = "expand-instruction-input";
    expandInstr.type = "text";
    expandInstr.style.width = "100%";
    setI18nPlaceholder(expandInstr, "book.expandInstrPlaceholder");
    expandInstrGroup.appendChild(expandInstrLabel);
    expandInstrGroup.appendChild(expandInstr);
    expandCard.appendChild(expandInstrGroup);

    expandBtn.addEventListener("click", async () => {
      loadEpoch += 1;
      const opEpoch = loadEpoch;
      expandBtn.disabled = true;
      try {
        const expanded = await expandChapter(chapter.id, {
          expected_version: chapter.current_version,
          custom_instruction: expandInstr.value.trim() || null,
        });
        if (opEpoch !== loadEpoch) {
          return;
        }
        activeDetail = expanded;
        expandInstr.value = "";
        pendingSelection = null;
        activeDiff = null;
        await reloadAfterChapterChange(chapter.id, opEpoch);
        if (opEpoch === loadEpoch) {
          notifyKey("book.statusExpanded", {
            version: activeDetail.chapter.current_version,
          });
        }
      } catch (err) {
        if (opEpoch === loadEpoch) {
          state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
        }
      } finally {
        expandBtn.disabled = false;
      }
    });
    chapterMain.appendChild(expandCard);

    // 5. Annotations List
    const annSection = el("div", "card");
    annSection.id = "annotations-list";
    annSection.setAttribute("data-user-content", "true");
    annSection.style.marginBottom = "1rem";
    const annHdrTitle = el("h3");
    setI18n(annHdrTitle, "book.annotationsTitle", {
      count: (annotations || []).length,
    });
    annSection.appendChild(annHdrTitle);

    if (!annotations || annotations.length === 0) {
      const emptyAnnP = el("p", "muted-text");
      setI18n(emptyAnnP, "book.annotationsEmpty");
      annSection.appendChild(emptyAnnP);
    } else {
      const stack = el("div", "list-stack");
      stack.style.marginTop = "0.6rem";
      for (const ann of annotations) {
        const item = el("div", "card-white");
        item.dataset.annotationId = ann.id;
        const meta = el("div", "section-header");
        const pills = el("div", "pill-list");

        const intentBadge = el("span", "badge");
        intentBadge.dataset.intent = String(ann.intent || "");
        intentBadge.appendChild(document.createTextNode(formatIntentLabel(ann.intent)));
        intentBadge.appendChild(el("span", "sr-only", ` ${ann.intent}`));
        pills.appendChild(intentBadge);

        const statusBadge = el(
          "span",
          ann.status === "applied" ? "badge badge-sage" : "badge badge-muted"
        );
        statusBadge.dataset.annStatus = String(ann.status || "");
        statusBadge.appendChild(
          document.createTextNode(formatAnnotationStatusLabel(ann.status))
        );
        statusBadge.appendChild(el("span", "sr-only", ` ${ann.status}`));
        pills.appendChild(statusBadge);

        pills.appendChild(
          el("span", "badge badge-muted", `[${ann.start_offset}..${ann.end_offset}]`)
        );
        meta.appendChild(pills);

        const itemActions = el("div", "form-actions");
        const exploreAnnBtn = el("button", "btn-secondary btn-sm");
        exploreAnnBtn.type = "button";
        setI18n(exploreAnnBtn, "book.exploreFurtherBtn");
        exploreAnnBtn.addEventListener("click", () => {
          if (typeof state.openFocusedInterview === "function") {
            void state.openFocusedInterview({
              focusChapterId: chapter.id,
              focusAnnotationId: ann.id,
            });
          }
        });
        itemActions.appendChild(exploreAnnBtn);

        if (ann.status === "pending") {
          const resolveBtn = el("button", "btn-ghost btn-sm");
          resolveBtn.type = "button";
          setI18n(resolveBtn, "book.resolveBtn");
          resolveBtn.addEventListener("click", async () => {
            loadEpoch += 1;
            const opEpoch = loadEpoch;
            resolveBtn.disabled = true;
            try {
              await updateAnnotation(ann.id, { status: "resolved" });
              if (opEpoch !== loadEpoch) {
                return;
              }
              await reloadAfterChapterChange(chapter.id, opEpoch);
              if (opEpoch === loadEpoch) {
                notifyKey("book.statusResolved");
              }
            } catch (err) {
              if (opEpoch === loadEpoch) {
                state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
              }
            } finally {
              resolveBtn.disabled = false;
            }
          });
          itemActions.appendChild(resolveBtn);
        }
        meta.appendChild(itemActions);
        item.appendChild(meta);

        const annQuoteEl = el("div", "quote-preview", ann.selected_quote);
        annQuoteEl.setAttribute("data-user-content", "true");
        item.appendChild(annQuoteEl);
        if (ann.note_text && ann.note_text.trim()) {
          const noteP = el("p", null, ann.note_text);
          noteP.setAttribute("data-user-content", "true");
          noteP.style.margin = "0.45rem 0 0";
          item.appendChild(noteP);
        } else if (ann.audio_id) {
          const audioNote = el("p", "muted-text");
          setI18n(audioNote, "book.audioOnlyFeedback");
          audioNote.style.margin = "0.45rem 0 0";
          item.appendChild(audioNote);
        }
        if (ann.audio_id) {
          const aBox = el("div", "audio-player-box");
          const player = document.createElement("audio");
          player.controls = true;
          player.preload = "metadata";
          player.src = getAudioStreamUrl(ann.audio_id);
          aBox.appendChild(player);
          item.appendChild(aBox);
        }
        stack.appendChild(item);
      }
      annSection.appendChild(stack);
    }
    chapterMain.appendChild(annSection);

    // 6. Linked Story Entries (Bidirectional + Timeline Reconciliation badge)
    const linkedCard = el("div", "card");
    const linkedTitle = el("h3");
    setI18n(linkedTitle, "book.linkedTimelineTitle", {
      count: (storyEntries || []).length,
    });
    linkedCard.appendChild(linkedTitle);

    const entryStack = el("div", "list-stack");
    entryStack.style.marginTop = "0.5rem";
    for (const se of storyEntries || []) {
      const row = el("div", "card-white");
      const rHdr = el("div", "section-header");
      const seTitle = el("strong", null, se.title);
      seTitle.setAttribute("data-user-content", "true");
      rHdr.appendChild(seTitle);

      const rPills = el("div", "pill-list");
      const seEraBadge = el("span", "badge", formatEraLabel(se.era));
      seEraBadge.dataset.era = String(se.era || "");
      rPills.appendChild(seEraBadge);

      if (se.reconciled_revision_id) {
        const recBadge = el("span", "badge badge-sage");
        recBadge.dataset.reconciled = "1";
        recBadge.appendChild(document.createTextNode(t("book.timelineUpdatedBadge")));
        recBadge.appendChild(el("span", "sr-only", ` ${t("book.dp5ReconciledSr")}`));
        rPills.appendChild(recBadge);
      }
      const goTimelineBtn = el("button", "btn-ghost btn-sm");
      goTimelineBtn.type = "button";
      setI18n(goTimelineBtn, "book.viewOnTimelineBtn");
      goTimelineBtn.addEventListener("click", () => {
        setSubTab("timeline");
      });
      rPills.appendChild(goTimelineBtn);
      rHdr.appendChild(rPills);
      row.appendChild(rHdr);

      const seText = el("p", "muted-text", se.narrative_text);
      seText.setAttribute("data-user-content", "true");
      row.appendChild(seText);
      entryStack.appendChild(row);
    }
    linkedCard.appendChild(entryStack);
    chapterMain.appendChild(linkedCard);
  }

  function renderTimelineView() {
    const existingEraEl = document.getElementById("timeline-era-filter");
    const existingTopicEl = document.getElementById("timeline-topic-filter");
    const prevEra = existingEraEl ? existingEraEl.value : "";
    const prevTopic = existingTopicEl ? existingTopicEl.value : "";

    timelineView.replaceChildren();
    const filterBar = el("form", "inline-form");
    filterBar.style.marginBottom = "1rem";

    const eraGroup = el("div", "field-group");
    const eraLbl = el("label");
    eraLbl.htmlFor = "timeline-era-filter";
    setI18n(eraLbl, "book.timelineEraLabel");

    const eraSelect = el("select");
    eraSelect.id = "timeline-era-filter";
    for (const [val, i18nKey] of [
      ["", "era.all"],
      ["bachpan", "era.bachpan"],
      ["youth", "era.youth"],
      ["career", "era.career"],
      ["family", "era.family"],
      ["milestones", "era.milestones"],
      ["reflections", "era.reflections"],
    ]) {
      const opt = el("option");
      opt.value = val;
      setI18n(opt, i18nKey);
      eraSelect.appendChild(opt);
    }
    eraSelect.value = prevEra;
    eraGroup.appendChild(eraLbl);
    eraGroup.appendChild(eraSelect);

    const topicGroup = el("div", "field-group");
    const topicLbl = el("label");
    topicLbl.htmlFor = "timeline-topic-filter";
    setI18n(topicLbl, "book.timelineTopicLabel");

    const topicInput = el("input");
    topicInput.id = "timeline-topic-filter";
    topicInput.type = "text";
    topicInput.value = prevTopic;
    setI18nPlaceholder(topicInput, "book.timelineTopicPlaceholder");
    topicGroup.appendChild(topicLbl);
    topicGroup.appendChild(topicInput);

    const applyBtn = el("button", "btn-secondary");
    applyBtn.id = "timeline-filter-btn";
    applyBtn.type = "submit";
    setI18n(applyBtn, "book.applyFilterBtn");

    filterBar.appendChild(eraGroup);
    filterBar.appendChild(topicGroup);
    filterBar.appendChild(applyBtn);

    const listEl = el("div", "list-stack");
    listEl.id = "timeline-entries-list";
    listEl.setAttribute("data-user-content", "true");

    function paintEntries(entries) {
      listEl.replaceChildren();
      if (!entries || entries.length === 0) {
        const emptyTl = el("p", "muted-text");
        setI18n(emptyTl, "book.timelineEmpty");
        listEl.appendChild(emptyTl);
        return;
      }
      for (const entry of entries) {
        const card = el("article", "timeline-item");
        const hdr = el("div", "section-header");
        const titleLeft = el("div");
        const tlTitle = el("strong", null, entry.title);
        tlTitle.setAttribute("data-user-content", "true");
        titleLeft.appendChild(tlTitle);
        const yearSpan = entry.year_start
          ? entry.year_end && entry.year_end !== entry.year_start
            ? ` (${entry.year_start}–${entry.year_end})`
            : ` (${entry.year_start})`
          : "";
        if (yearSpan) {
          titleLeft.appendChild(el("span", "muted-text", yearSpan));
        }

        const pills = el("div", "pill-list");
        const tlEraBadge = el("span", "badge", formatEraLabel(entry.era));
        tlEraBadge.dataset.era = String(entry.era || "");
        pills.appendChild(tlEraBadge);
        if (entry.reconciled_revision_id) {
          const factBadge = el("span", "badge badge-sage");
          setI18n(factBadge, "book.factReconciledBadge");
          pills.appendChild(factBadge);
        }
        if (entry.chapter_id) {
          const openChBtn = el("button", "btn-ghost btn-sm");
          openChBtn.type = "button";
          setI18n(openChBtn, "book.openChapterBtn");
          openChBtn.addEventListener("click", () => {
            setSubTab("chapters");
            void loadChapter(entry.chapter_id);
          });
          pills.appendChild(openChBtn);
        }

        hdr.appendChild(titleLeft);
        hdr.appendChild(pills);
        card.appendChild(hdr);

        const tlText = el("p", null, entry.narrative_text);
        tlText.setAttribute("data-user-content", "true");
        card.appendChild(tlText);

        const tagPills = el("div", "pill-list");
        for (const p of entry.people_tags || []) {
          const pBadge = el("span", "badge badge-muted", t("book.peopleTag", { val: p }));
          pBadge.dataset.peopleVal = String(p);
          tagPills.appendChild(pBadge);
        }
        for (const pl of entry.place_tags || []) {
          const plBadge = el("span", "badge badge-muted", t("book.placeTag", { val: pl }));
          plBadge.dataset.placeVal = String(pl);
          tagPills.appendChild(plBadge);
        }
        for (const tag of entry.topic_tags || []) {
          tagPills.appendChild(el("span", "badge badge-muted", `#${tag}`));
        }
        if (tagPills.childNodes.length > 0) {
          card.appendChild(tagPills);
        }

        if (entry.source_audio_id) {
          const aBox = el("div", "audio-player-box");
          const player = document.createElement("audio");
          player.controls = true;
          player.preload = "metadata";
          player.src = getAudioStreamUrl(entry.source_audio_id);
          aBox.appendChild(player);
          card.appendChild(aBox);
        }

        listEl.appendChild(card);
      }
    }

    filterBar.addEventListener("submit", async (evt) => {
      evt.preventDefault();
      if (!state.profileId) {
        return;
      }
      try {
        const res = await getTimeline(state.profileId, {
          era: eraSelect.value || undefined,
          topic: topicInput.value.trim() || undefined,
        });
        timelineEntries = res.entries || [];
        paintEntries(timelineEntries);
      } catch (err) {
        state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
      }
    });

    timelineView.appendChild(filterBar);
    timelineView.appendChild(listEl);
    paintEntries(timelineEntries);
  }

  async function loadChapter(chapterId, parentEpoch = null) {
    let opEpoch = parentEpoch;
    if (opEpoch === null || opEpoch === undefined) {
      loadEpoch += 1;
      opEpoch = loadEpoch;
    } else if (opEpoch !== loadEpoch) {
      return false;
    }

    if (isBookListening && typeof audioCtrl.stopAllAudio === "function") {
      audioCtrl.stopAllAudio();
    }
    resetListenState();

    if (!chapterId) {
      activeChapterId = null;
      activeDetail = null;
      revisions = [];
      renderChapterSelect();
      renderChapterDetail();
      return true;
    }
    try {
      const [detail, revList] = await Promise.all([
        getChapterDetail(chapterId),
        listRevisions(chapterId),
      ]);
      if (opEpoch !== loadEpoch) {
        return false;
      }
      activeChapterId = chapterId;
      activeDetail = detail;
      revisions = revList || [];
      pendingSelection = null;
      renderChapterSelect();
      renderChapterDetail();
      return true;
    } catch (err) {
      if (opEpoch === loadEpoch) {
        state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
      }
      return false;
    }
  }

  async function reloadAfterChapterChange(chapterId, parentEpoch = null) {
    if (!state.profileId) {
      return false;
    }
    let opEpoch = parentEpoch;
    if (opEpoch === null || opEpoch === undefined) {
      loadEpoch += 1;
      opEpoch = loadEpoch;
    } else if (opEpoch !== loadEpoch) {
      return false;
    }
    const [chList, tlRes] = await Promise.all([
      listChapters(state.profileId),
      getTimeline(state.profileId),
    ]);
    if (opEpoch !== loadEpoch) {
      return false;
    }
    chapters = chList || [];
    timelineEntries = tlRes.entries || [];
    const ok = await loadChapter(chapterId, opEpoch);
    if (!ok || opEpoch !== loadEpoch) {
      return false;
    }
    renderTimelineView();
    return true;
  }

  chaptersSubBtn.addEventListener("click", () => {
    setSubTab("chapters");
  });
  timelineSubBtn.addEventListener("click", () => {
    setSubTab("timeline");
  });

  compileBtn.addEventListener("click", async () => {
    if (!state.profileId) {
      return;
    }
    loadEpoch += 1;
    const opEpoch = loadEpoch;
    compileBtn.disabled = true;
    try {
      const res = await compileBook(state.profileId, {});
      if (opEpoch !== loadEpoch) {
        return;
      }
      chapters = res.chapters || [];
      const tlRes = await getTimeline(state.profileId);
      if (opEpoch !== loadEpoch) {
        return;
      }
      timelineEntries = tlRes.entries || [];
      const targetId =
        chapters.length > 0
          ? chapters.some((c) => c.id === activeChapterId)
            ? activeChapterId
            : chapters[0].id
          : null;
      const ok = await loadChapter(targetId, opEpoch);
      if (!ok || opEpoch !== loadEpoch) {
        return;
      }
      renderTimelineView();
      notifyKey("book.statusCompiled", {
        chapters: chapters.length,
        timeline: res.timeline_count,
      });
    } catch (err) {
      if (opEpoch === loadEpoch) {
        state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
      }
    } finally {
      compileBtn.disabled = false;
    }
  });

  async function runExport(fmt) {
    if (!state.profileId) {
      return;
    }
    try {
      const exported = await exportBook(state.profileId, fmt);
      lastExport = exported;
      renderExportPanel();
      const mime =
        fmt === "json" ? "application/json;charset=utf-8" : "text/markdown;charset=utf-8";
      const blob = new Blob([exported.content], { type: mime });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = exported.filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      notifyKey("book.statusExported", { filename: exported.filename });
    } catch (err) {
      state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
    }
  }

  exportMdBtn.addEventListener("click", () => {
    void runExport("markdown");
  });
  exportJsonBtn.addEventListener("click", () => {
    void runExport("json");
  });

  searchForm.addEventListener("submit", async (evt) => {
    evt.preventDefault();
    if (!state.profileId) {
      return;
    }
    const q = searchInput.value.trim();
    if (!q) {
      searchHits = null;
      renderSearchPanel();
      return;
    }
    try {
      searchHits = await searchStories(state.profileId, q);
      renderSearchPanel();
    } catch (err) {
      state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
    }
  });

  searchClearBtn.addEventListener("click", () => {
    searchInput.value = "";
    searchHits = null;
    renderSearchPanel();
  });

  // Track selection changes cleanly even if mouseup occurs slightly outside proseEl
  document.addEventListener("selectionchange", () => {
    const proseEl = document.getElementById("chapter-prose");
    if (!proseEl || !activeDetail) {
      return;
    }
    const activeEl = document.activeElement;
    if (
      activeEl &&
      (activeEl.tagName === "TEXTAREA" || activeEl.tagName === "INPUT")
    ) {
      return;
    }
    const nfcContent = String(activeDetail.revision.content || "").normalize("NFC");
    captureSelectionFromProse(proseEl, nfcContent);
  });

  /**
   * Non-destructive in-place i18n patching (INV-6):
   * Preserves #annotation-note-input, #expand-instruction-input, #timeline-topic-filter,
   * pendingSelection, pendingAnnAudio, open .provenance-details, and active TTS playback.
   */
  function applyI18n() {
    renderChapterSelect();

    const listenBtn = document.getElementById("book-listen-btn");
    if (listenBtn) {
      listenBtn.textContent = isBookListening
        ? t("book.stopListenBtn")
        : t("book.listenBtn");
    }

    const annRecordBtn = document.getElementById("annotation-record-btn");
    if (annRecordBtn) {
      annRecordBtn.textContent = isAnnRecording
        ? t("book.annStopRecordBtn")
        : t("book.annRecordBtn");
    }

    const offsetEl = document.getElementById("highlight-offset-badge");
    if (offsetEl) {
      offsetEl.textContent = pendingSelection
        ? t("book.offsetSelected", {
            start: pendingSelection.start_offset,
            end: pendingSelection.end_offset,
          })
        : t("book.offsetPrompt");
    }

    const previewEl = document.getElementById("highlight-quote-preview");
    if (previewEl && !pendingSelection) {
      previewEl.textContent = t("book.quotePrompt");
    }

    // Update chapter/paragraph provenance summaries & already-loaded drawer labels in place
    for (const summary of chapterMain.querySelectorAll(".provenance-details > summary")) {
      summary.textContent = PROVENANCE_LABELS.summary_toggle;
    }
    for (const emptyProv of chapterMain.querySelectorAll("[data-prov-empty='1']")) {
      emptyProv.textContent = PROVENANCE_LABELS.no_sources;
    }
    for (const kindBadge of chapterMain.querySelectorAll(".provenance-meta [data-source-kind]")) {
      kindBadge.textContent = formatProvenanceSourceLabel(kindBadge.dataset.sourceKind);
    }

    // Update era badges in place
    for (const eraBadge of container.querySelectorAll("[data-era]")) {
      eraBadge.textContent = formatEraLabel(eraBadge.dataset.era);
    }

    // Update diff header in place if open
    const diffHdr = chapterMain.querySelector("[data-diff-heading='1']");
    if (diffHdr && activeDiff) {
      diffHdr.textContent = t("book.diffHeading", {
        from: activeDiff.from_version,
        to: activeDiff.to_version,
        added: activeDiff.added_lines,
        removed: activeDiff.removed_lines,
      });
    }

    // Update annotation cards in place without wiping list or inputs
    const annListEl = document.getElementById("annotations-list");
    if (annListEl) {
      for (const intentBadge of annListEl.querySelectorAll("[data-intent]")) {
        updateBadgeLabelKeepingSrOnly(
          intentBadge,
          formatIntentLabel(intentBadge.dataset.intent)
        );
      }
      for (const stBadge of annListEl.querySelectorAll("[data-ann-status]")) {
        updateBadgeLabelKeepingSrOnly(
          stBadge,
          formatAnnotationStatusLabel(stBadge.dataset.annStatus)
        );
      }
    }

    // Update linked timeline reconciled badges in place
    for (const recBadge of chapterMain.querySelectorAll("[data-reconciled='1']")) {
      updateBadgeLabelKeepingSrOnly(recBadge, t("book.timelineUpdatedBadge"));
    }

    // Update search & export headers in place
    const searchHdr = searchPanel.querySelector("[data-search-header='1']");
    if (searchHdr && searchHits) {
      searchHdr.textContent = t("book.searchResultsTitle", {
        query: searchHits.query,
        count: searchHits.hits.length,
      });
    }
    const expHdr = exportPanel.querySelector("[data-export-title='1']");
    if (expHdr && lastExport) {
      expHdr.textContent = t("book.exportedTitle", {
        format: lastExport.format.toUpperCase(),
        filename: lastExport.filename,
      });
    }

    // Update timeline tag badges in place without wiping #timeline-topic-filter
    for (const pBadge of timelineView.querySelectorAll("[data-people-val]")) {
      pBadge.textContent = t("book.peopleTag", { val: pBadge.dataset.peopleVal });
    }
    for (const plBadge of timelineView.querySelectorAll("[data-place-val]")) {
      plBadge.textContent = t("book.placeTag", { val: plBadge.dataset.placeVal });
    }
  }

  async function refresh() {
    loadEpoch += 1;
    const opEpoch = loadEpoch;
    if (!state.profileId) {
      chapters = [];
      timelineEntries = [];
      activeChapterId = null;
      activeDetail = null;
      revisions = [];
      searchHits = null;
      lastExport = null;
      renderSearchPanel();
      renderExportPanel();
      renderChapterSelect();
      renderChapterDetail();
      renderTimelineView();
      return;
    }
    try {
      const [chList, tlRes] = await Promise.all([
        listChapters(state.profileId),
        getTimeline(state.profileId),
      ]);
      if (opEpoch !== loadEpoch) {
        return;
      }
      chapters = chList || [];
      timelineEntries = tlRes.entries || [];
      const stillValid = chapters.some((c) => c.id === activeChapterId);
      const targetChapterId =
        stillValid && activeChapterId
          ? activeChapterId
          : chapters.length > 0
            ? chapters[0].id
            : null;

      const noteEl = document.getElementById("annotation-note-input");
      const hasUnsavedNote = Boolean(noteEl && noteEl.value.trim().length > 0);
      const hasDirtyDraft = pendingSelection !== null || hasUnsavedNote;
      const targetSummary = targetChapterId
        ? chapters.find((c) => c.id === targetChapterId)
        : null;
      const currentRevisionId = activeDetail?.revision?.id || null;
      const revisionUnchanged = Boolean(
        targetSummary &&
          currentRevisionId &&
          targetSummary.current_revision_id === currentRevisionId
      );

      if (revisionUnchanged && hasDirtyDraft) {
        renderChapterSelect();
        renderTimelineView();
        return;
      }

      const ok = await loadChapter(targetChapterId, opEpoch);
      if (!ok || opEpoch !== loadEpoch) {
        return;
      }
      renderTimelineView();
    } catch (err) {
      if (opEpoch === loadEpoch) {
        state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
      }
    }
  }

  function teardownMedia() {
    if (typeof audioCtrl.stopAllAudio === "function") {
      audioCtrl.stopAllAudio();
    } else if (typeof audioCtrl.abortRecording === "function") {
      audioCtrl.abortRecording();
    }
    isAnnRecording = false;
    const recBtn = document.getElementById("annotation-record-btn");
    if (recBtn) {
      recBtn.textContent = t("book.annRecordBtn");
      recBtn.classList.remove("btn-recording");
      recBtn.disabled = !audioCtrl.isSupported;
    }
    resetListenState();
  }

  function resetForProfileSwitch() {
    loadEpoch += 1;
    chapterProvenanceCache.clear();
    chapterProvenanceInFlight.clear();
    teardownMedia();
    pendingSelection = null;
    pendingAnnAudio = null;
    activeDiff = null;
    lastExport = null;
    searchHits = null;
    const noteEl = document.getElementById("annotation-note-input");
    if (noteEl) {
      noteEl.value = "";
    }
    const previewEl = document.getElementById("highlight-quote-preview");
    if (previewEl) {
      previewEl.textContent = t("book.quotePrompt");
    }
    const offsetEl = document.getElementById("highlight-offset-badge");
    if (offsetEl) {
      offsetEl.textContent = t("book.offsetPrompt");
    }
    const annAudioEl = document.getElementById("annotation-pending-audio");
    if (annAudioEl) {
      annAudioEl.replaceChildren();
      annAudioEl.classList.add("hidden");
    }
    renderSearchPanel();
    renderExportPanel();
  }

  return {
    refresh,
    applyI18n,
    teardownMedia,
    resetForProfileSwitch,
  };
}
