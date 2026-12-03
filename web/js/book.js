/**
 * Interactive Book, Chronological Timeline, FTS5 Search & Highlight controller (M7-web).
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
  formatFriendlyError,
  formatProvenanceSourceLabel,
  formatTimestampUtc,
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

const ERA_LABELS = Object.freeze({
  bachpan: "बचपन · Bachpan",
  youth: "जवानी · Youth",
  career: "कामकाज · Career",
  family: "परिवार · Family",
  milestones: "ख़ास पड़ाव · Milestones",
  reflections: "सोच और सीख · Reflections",
});

function formatEraLabel(era) {
  const key = String(era || "").trim();
  return ERA_LABELS[key] || key;
}

const INTENT_LABELS = Object.freeze({
  expand: "विस्तार करें · Expand",
  correct_fact: "तथ्य सुधारें · Correct Fact",
  change_tone: "अंदाज़ बदलें · Change Tone",
  add_detail: "जानकारी जोड़ें · Add Detail",
  praise: "पसंद आया · Keep As-Is",
});

const ANN_STATUS_LABELS = Object.freeze({
  pending: "बाकी · Pending",
  applied: "जुड़ गया · Applied",
  resolved: "पूरा हुआ · Resolved",
  dismissed: "हटाया गया · Dismissed",
});

/**
 * Render prose strictly using DOM Text nodes and <mark> elements (INV-4, INV-5).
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

function renderProvenanceSources(drawerEl, sources, emptyText = PROVENANCE_LABELS.no_sources) {
  drawerEl.replaceChildren();
  const list = Array.isArray(sources) ? sources : [];
  if (list.length === 0) {
    drawerEl.appendChild(el("p", "muted-text", emptyText));
    return;
  }
  for (const rec of list) {
    const item = el("div", "provenance-source-item");
    const meta = el("div", "provenance-meta");
    meta.appendChild(
      el("span", "badge badge-sage", formatProvenanceSourceLabel(rec.source_kind))
    );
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
      item.appendChild(el("blockquote", "provenance-quote", String(rec.source_quote).trim()));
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
  let loadEpoch = 0;
  const chapterProvenanceCache = new Map();
  const chapterProvenanceInFlight = new Map();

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

  // Top Toolbar: Compile, Export, Search, Sub-tabs
  const toolbar = el("div", "book-toolbar");
  const leftTools = el("div", "form-actions");

  const compileBtn = el("button", "btn-primary", "किताब तैयार करें · Compile Book & Timeline");
  compileBtn.id = "compile-book-btn";
  compileBtn.type = "button";

  const exportMdBtn = el("button", "btn-secondary btn-sm", "Markdown · Export");
  exportMdBtn.id = "export-md-btn";
  exportMdBtn.type = "button";

  const exportJsonBtn = el("button", "btn-secondary btn-sm", "JSON · Export");
  exportJsonBtn.id = "export-json-btn";
  exportJsonBtn.type = "button";

  leftTools.appendChild(compileBtn);
  leftTools.appendChild(exportMdBtn);
  leftTools.appendChild(exportJsonBtn);

  const searchForm = el("form", "search-bar");
  searchForm.id = "book-search-form";
  const searchInput = el("input");
  searchInput.id = "book-search-input";
  searchInput.type = "search";
  searchInput.setAttribute("aria-label", "कहानी खोजें · Search stories");
  searchInput.placeholder = "कहानी खोजें (जैसे नानी / Nani / लखनऊ)...";
  const searchBtn = el("button", "btn-secondary btn-sm", "खोजें · Search");
  searchBtn.id = "book-search-btn";
  searchBtn.type = "submit";
  const searchClearBtn = el("button", "btn-ghost btn-sm hidden", "साफ़ करें · Clear");
  searchClearBtn.id = "book-search-clear-btn";
  searchClearBtn.type = "button";
  searchForm.appendChild(searchInput);
  searchForm.appendChild(searchBtn);
  searchForm.appendChild(searchClearBtn);

  const subtabBar = el("div", "subtab-bar");
  const chaptersSubBtn = el("button", "subtab-btn active", "अध्याय · Chapters");
  chaptersSubBtn.id = "subtab-chapters-btn";
  chaptersSubBtn.type = "button";
  const timelineSubBtn = el("button", "subtab-btn", "समयरेखा · Timeline");
  timelineSubBtn.id = "subtab-timeline-btn";
  timelineSubBtn.type = "button";
  subtabBar.appendChild(chaptersSubBtn);
  subtabBar.appendChild(timelineSubBtn);

  toolbar.appendChild(leftTools);
  toolbar.appendChild(searchForm);
  toolbar.appendChild(subtabBar);
  container.appendChild(toolbar);

  // Search results & Export preview panels
  const searchPanel = el("section", "card hidden");
  searchPanel.id = "search-results-panel";
  searchPanel.style.marginBottom = "1rem";
  container.appendChild(searchPanel);

  const exportPanel = el("section", "card hidden");
  exportPanel.id = "book-export-panel";
  exportPanel.style.marginBottom = "1rem";
  container.appendChild(exportPanel);

  // Chapters View Container
  const chaptersView = el("div", "studio-layout");
  chaptersView.id = "book-chapters-view";

  const chapterSidebar = el("aside", "sidebar-card");
  chapterSidebar.appendChild(el("h3", null, "अध्याय · Chapters"));
  const chapterListEl = el("div", "list-stack");
  chapterListEl.id = "chapter-list";
  chapterListEl.style.marginTop = "0.6rem";
  chapterSidebar.appendChild(chapterListEl);

  const chapterMain = el("div");
  chapterMain.id = "chapter-reader-main";

  chaptersView.appendChild(chapterSidebar);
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
      listenBtn.textContent = "🔊 सुनें · Listen to Chapter";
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
    hdr.appendChild(
      el(
        "h3",
        null,
        `खोज के परिणाम · Search Results for "${searchHits.query}" (${searchHits.hits.length})`
      )
    );
    searchPanel.appendChild(hdr);

    if (searchHits.hits.length === 0) {
      searchPanel.appendChild(
        el(
          "p",
          "muted-text",
          "कोई मिलती-जुलती कहानी नहीं मिली · No matching story entries found."
        )
      );
      return;
    }

    const stack = el("div", "list-stack");
    for (const hit of searchHits.hits) {
      const card = el("div", "card-white");
      const top = el("div", "section-header");
      top.appendChild(el("strong", null, hit.entry.title));
      const metaPills = el("div", "pill-list");
      const eraBadge = el("span", "badge", formatEraLabel(hit.entry.era));
      metaPills.appendChild(eraBadge);
      if (hit.entry.chapter_id) {
        const jumpBtn = el("button", "btn-ghost btn-sm", "अध्याय खोलें · Open Chapter");
        jumpBtn.type = "button";
        jumpBtn.addEventListener("click", () => {
          setSubTab("chapters");
          void loadChapter(hit.entry.chapter_id);
        });
        metaPills.appendChild(jumpBtn);
      }
      top.appendChild(metaPills);
      card.appendChild(top);

      const snip = el("p", "muted-text");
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
    hdr.appendChild(
      el(
        "h3",
        null,
        `निर्यात · Exported ${lastExport.format.toUpperCase()}: ${lastExport.filename}`
      )
    );
    const closeBtn = el("button", "btn-ghost btn-sm", "बंद करें · Dismiss");
    closeBtn.type = "button";
    closeBtn.addEventListener("click", () => {
      lastExport = null;
      renderExportPanel();
    });
    hdr.appendChild(closeBtn);
    exportPanel.appendChild(hdr);

    const pre = el("pre", "diff-box");
    pre.id = "book-export-preview";
    pre.textContent = lastExport.content;
    exportPanel.appendChild(pre);
  }

  function renderChapterList() {
    chapterListEl.replaceChildren();
    if (chapters.length === 0) {
      chapterListEl.appendChild(
        el(
          "p",
          "muted-text",
          "अभी कोई अध्याय नहीं बना है — बातचीत के बाद 'किताब तैयार करें' दबाएं। No chapters compiled yet."
        )
      );
      return;
    }
    for (const ch of chapters) {
      const btn = el("button", "nav-item-btn");
      btn.type = "button";
      btn.dataset.chapterId = ch.id;
      if (ch.id === activeChapterId) {
        btn.classList.add("active");
      }
      btn.appendChild(el("strong", null, ch.title));
      btn.appendChild(
        el(
          "span",
          "muted-text",
          `${formatEraLabel(ch.era)} · v${ch.current_version} · ${ch.pending_annotations_count} लंबित · pending`
        )
      );
      btn.addEventListener("click", () => {
        void loadChapter(ch.id);
      });
      chapterListEl.appendChild(btn);
    }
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
      offsetEl.textContent = `चुना गया हिस्सा · [${safeStart}..${safeEnd}]`;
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
    if (activeProfile && activeProfile.preferred_language === "hindi") {
      return "hi-IN";
    }
    return "en-IN";
  }

  function renderChapterDetail() {
    resetListenState();
    chapterMain.replaceChildren();
    if (!activeDetail) {
      chapterMain.appendChild(
        el(
          "div",
          "card",
          "पढ़ने और टिप्पणी करने के लिए बाईं ओर से अध्याय चुनें या किताब तैयार करें। Select or compile a chapter to read and revise."
        )
      );
      return;
    }

    const { chapter, revision, annotations, story_entries: storyEntries } = activeDetail;
    const nfcContent = String(revision.content || "").normalize("NFC");

    // Chapter Header, Read-Aloud & Revision Controls
    const headerCard = el("div", "card");
    headerCard.style.marginBottom = "1rem";

    const topRow = el("div", "section-header");
    const titleWrap = el("div");
    titleWrap.appendChild(el("h2", null, chapter.title));
    const badgeRow = el("div", "pill-list");
    badgeRow.style.marginTop = "0.3rem";
    badgeRow.appendChild(el("span", "badge", formatEraLabel(chapter.era)));
    badgeRow.appendChild(
      el("span", "badge badge-sage", `वर्तमान रूप · Current v${chapter.current_version}`)
    );
    badgeRow.appendChild(el("span", "badge badge-muted", revision.change_summary));
    titleWrap.appendChild(badgeRow);

    const headerActions = el("div", "form-actions");

    const listenBtn = el("button", "btn-primary", "🔊 सुनें · Listen to Chapter");
    listenBtn.id = "book-listen-btn";
    listenBtn.type = "button";
    listenBtn.setAttribute("aria-pressed", "false");

    const exploreChapterBtn = el(
      "button",
      "btn-secondary btn-sm",
      "इस अध्याय पर बात करें · Explore Chapter in Interview"
    );
    exploreChapterBtn.id = "explore-chapter-btn";
    exploreChapterBtn.type = "button";
    exploreChapterBtn.addEventListener("click", () => {
      if (typeof state.openFocusedInterview === "function") {
        void state.openFocusedInterview({ focusChapterId: chapter.id });
      }
    });

    headerActions.appendChild(listenBtn);
    headerActions.appendChild(exploreChapterBtn);
    topRow.appendChild(titleWrap);
    topRow.appendChild(headerActions);
    headerCard.appendChild(topRow);

    // Revision Selector + Diff + Restore
    const revRow = el("div", "form-actions");
    const revSelect = el("select");
    revSelect.id = "revision-select";
    revSelect.setAttribute("aria-label", "अध्याय का संस्करण चुनें · Select Chapter Revision");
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

    const diffBtn = el("button", "btn-ghost btn-sm", "बदलाव देखें · Diff Selected vs Current");
    diffBtn.id = "diff-revisions-btn";
    diffBtn.type = "button";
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

    const restoreBtn = el(
      "button",
      "btn-ghost btn-sm",
      "पुराना रूप वापस लाएं · Restore Selected Revision"
    );
    restoreBtn.id = "restore-revision-btn";
    restoreBtn.type = "button";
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
          state.notifyStatus(
            `संस्करण v${targetVer} को नए सुरक्षित रूप v${activeDetail.chapter.current_version} के रूप में सहेजा गया। Restored v${targetVer} as v${activeDetail.chapter.current_version}.`
          );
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
    headerCard.appendChild(revRow);

    const diffContainer = el("div", "hidden");
    diffContainer.id = "revision-diff-container";
    diffContainer.style.marginTop = "0.75rem";
    headerCard.appendChild(diffContainer);

    function renderDiffBox() {
      diffContainer.replaceChildren();
      if (!activeDiff) {
        diffContainer.classList.add("hidden");
        return;
      }
      diffContainer.classList.remove("hidden");
      diffContainer.appendChild(
        el(
          "div",
          "muted-text",
          `अंतर · Diff v${activeDiff.from_version} -> v${activeDiff.to_version} (+${activeDiff.added_lines} / -${activeDiff.removed_lines})`
        )
      );
      const box = el("div", "diff-box");
      box.id = "revision-diff-box";
      if (!activeDiff.unified_diff || activeDiff.unified_diff.length === 0) {
        box.appendChild(
          el("div", "diff-line", "इन दोनों संस्करणों में कोई अंतर नहीं है। No textual differences.")
        );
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
    if (activeDiff) {
      renderDiffBox();
    }

    const chapterProvDetails = el("details", "provenance-details");
    chapterProvDetails.id = "chapter-provenance-details";
    const chapterProvSummary = el("summary", null, PROVENANCE_LABELS.summary_toggle);
    const chapterProvDrawer = el("div", "provenance-drawer");
    chapterProvDetails.appendChild(chapterProvSummary);
    chapterProvDetails.appendChild(chapterProvDrawer);
    let chapterProvRendered = false;
    chapterProvDetails.addEventListener("toggle", async () => {
      if (!chapterProvDetails.open || chapterProvRendered) {
        return;
      }
      chapterProvDrawer.replaceChildren(el("p", "muted-text", "Loading..."));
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
    headerCard.appendChild(chapterProvDetails);

    chapterMain.appendChild(headerCard);

    // Chapter Prose with DOM Text-node <mark> rendering & Tap-to-Comment sibling blocks
    const proseEl = el("article", "chapter-prose");
    proseEl.id = "chapter-prose";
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

      // Slice pre-filtered revision annotations into paragraph-local offsets (INV-5)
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

      // Zero-drag Tap-to-Comment & Provenance sibling controls ONLY for non-empty paragraphs (REQ-6, REQ-9, INV-5, INV-6)
      if (paraText.trim().length > 0) {
        const segIdx = speakSegments.length;
        speakSegments.push(paraText.trim());
        blockEl.dataset.speakIdx = String(segIdx);
        blockEl.dataset.paraIndex = String(segIdx);

        const actionsRow = el("div", "para-actions");
        const commentBtn = el(
          "button",
          "btn-ghost btn-sm para-comment-btn",
          "💬 इस पैराग्राफ पर बोलें · Comment on this paragraph"
        );
        commentBtn.type = "button";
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
        paraProvDetails.appendChild(paraProvSummary);
        paraProvDetails.appendChild(paraProvDrawer);
        let paraProvRendered = false;
        paraProvDetails.addEventListener("toggle", async () => {
          if (!paraProvDetails.open || paraProvRendered) {
            return;
          }
          paraProvDrawer.replaceChildren(el("p", "muted-text", "Loading..."));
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
        state.notifyStatus("अध्याय सुनना रोका गया · Stopped chapter read-aloud.");
        return;
      }
      if (speakSegments.length === 0) {
        state.notifyStatus("इस अध्याय में पढ़ने के लिए कोई पाठ नहीं है · Chapter has no text to read.");
        return;
      }
      isBookListening = true;
      listenBtn.textContent = "⏹ रोकें · Stop Listening";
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
                  state.notifyStatus("अध्याय पढ़ना पूरा हुआ · Finished reading chapter aloud.");
                },
                onCancel() {
                  resetListenState();
                },
                onError() {
                  resetListenState();
                  state.notifyStatus(
                    "इस ब्राउज़र में बोलकर सुनाने की आवाज़ उपलब्ध नहीं है — आप आराम से पढ़ सकते हैं। Read-aloud voice is unavailable in this browser."
                  );
                },
              }
            )
          : false;

      if (!started) {
        resetListenState();
        state.notifyStatus(
          "इस ब्राउज़र में बोलकर सुनाने की आवाज़ उपलब्ध नहीं है — आप आराम से पढ़ सकते हैं। Read-aloud voice is unavailable in this browser."
        );
      }
    });

    proseEl.addEventListener("mouseup", () => {
      captureSelectionFromProse(proseEl, nfcContent);
    });
    proseEl.addEventListener("keyup", () => {
      captureSelectionFromProse(proseEl, nfcContent);
    });
    chapterMain.appendChild(proseEl);

    // Highlight & Feedback Composer
    const composerCard = el("form", "card");
    composerCard.id = "annotation-composer";
    composerCard.style.marginBottom = "1rem";

    const compHdr = el("div", "section-header");
    compHdr.appendChild(
      el("h3", null, "अंश पर टिप्पणी जोड़ें · Highlight Passage & Attach Feedback")
    );
    const offsetBadge = el(
      "span",
      "badge badge-muted",
      pendingSelection
        ? `चुना गया हिस्सा · [${pendingSelection.start_offset}..${pendingSelection.end_offset}]`
        : "नीचे पैराग्राफ चुनें · Select passage above"
    );
    offsetBadge.id = "highlight-offset-badge";
    compHdr.appendChild(offsetBadge);
    composerCard.appendChild(compHdr);

    const quotePreview = el(
      "div",
      "quote-preview",
      pendingSelection
        ? pendingSelection.selected_quote
        : "ऊपर किसी भी पैराग्राफ पर 'इस पैराग्राफ पर बोलें' दबाएं या माउस से कोई लाइन चुनें। Tap 'Comment on this paragraph' above or select a sentence."
    );
    quotePreview.id = "highlight-quote-preview";
    quotePreview.style.marginBottom = "0.7rem";
    composerCard.appendChild(quotePreview);

    const fieldsGrid = el("div", "grid-2");
    const intentGroup = el("div", "field-group");
    const intentLabel = el("label", null, "किस तरह का बदलाव चाहिए · Feedback Intent");
    intentLabel.htmlFor = "annotation-intent";
    const intentSelect = el("select");
    intentSelect.id = "annotation-intent";
    for (const [val, label] of [
      ["expand", "और विस्तार करें · Expand (add depth & warmth)"],
      ["correct_fact", "तथ्य सुधारें · Correct Fact (reconciles Timeline)"],
      ["change_tone", "अंदाज़ बदलें · Change Tone"],
      ["add_detail", "और जानकारी जोड़ें · Add Detail"],
      ["praise", "बहुत अच्छा है · Praise / Keep As-Is"],
    ]) {
      const opt = el("option", null, label);
      opt.value = val;
      intentSelect.appendChild(opt);
    }
    intentGroup.appendChild(intentLabel);
    intentGroup.appendChild(intentSelect);

    const noteGroup = el("div", "field-group");
    const noteLabel = el(
      "label",
      null,
      "लिखकर बताएं (आवाज़ रिकॉर्ड की हो तो वैकल्पिक) · Text Note"
    );
    noteLabel.htmlFor = "annotation-note-input";
    const noteInput = el("textarea");
    noteInput.id = "annotation-note-input";
    noteInput.rows = 2;
    noteInput.placeholder = "बताएं क्या जोड़ना, सुधारना या बदलना है... Describe what to expand or correct";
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
      annAudioPreview.appendChild(
        el("span", "badge badge-sage", "आवाज़ की टिप्पणी तैयार है · Feedback audio ready")
      );
      const player = document.createElement("audio");
      player.controls = true;
      player.preload = "metadata";
      player.src = pendingAnnAudio.playback_url;
      const clearBtn = el("button", "btn-ghost btn-sm", "आवाज़ हटाएं · Remove Audio");
      clearBtn.type = "button";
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

    const annRecordBtn = el(
      "button",
      "btn-secondary btn-sm",
      "🎙️ आवाज़ में टिप्पणी · Record Voice Feedback"
    );
    annRecordBtn.id = "annotation-record-btn";
    annRecordBtn.type = "button";
    if (!audioCtrl.isSupported) {
      annRecordBtn.disabled = true;
    }

    const annFileInput = el("input");
    annFileInput.id = "annotation-audio-file";
    annFileInput.type = "file";
    annFileInput.accept = "audio/webm,audio/ogg,audio/wav,audio/mp4,audio/mpeg";
    annFileInput.className = "hidden";

    const annUploadBtn = el(
      "button",
      "btn-ghost btn-sm",
      "ऑडियो फ़ाइल जोड़ें · Upload Audio Feedback"
    );
    annUploadBtn.id = "annotation-upload-audio-btn";
    annUploadBtn.type = "button";

    const saveAnnBtn = el("button", "btn-primary btn-sm", "टिप्पणी सहेजें · Save Highlight");
    saveAnnBtn.id = "save-annotation-btn";
    saveAnnBtn.type = "submit";

    annRecordBtn.addEventListener("click", async () => {
      if (!state.profileId) {
        return;
      }
      try {
        if (!audioCtrl.isRecording()) {
          annRecordBtn.disabled = true;
          const recStart = await audioCtrl.startRecording({ enableSpeechCaption: false });
          if (!recStart || !recStart.recording || !audioCtrl.isRecording()) {
            if (!audioCtrl.isRecording()) {
              annRecordBtn.textContent = "🎙️ आवाज़ में टिप्पणी · Record Voice Feedback";
              annRecordBtn.classList.remove("btn-recording");
            }
            annRecordBtn.disabled = !audioCtrl.isSupported;
            return;
          }
          annRecordBtn.textContent = "⏹ रिकॉर्डिंग रोकें · Stop Voice Feedback";
          annRecordBtn.classList.add("btn-recording");
          annRecordBtn.disabled = !audioCtrl.isSupported;
        } else {
          annRecordBtn.disabled = true;
          const rec = await audioCtrl.stopRecording();
          annRecordBtn.textContent = "🎙️ आवाज़ में टिप्पणी · Record Voice Feedback";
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
            state.notifyStatus("आवाज़ की टिप्पणी सहेजने के लिए तैयार है। Voice feedback uploaded.");
          }
        }
      } catch (err) {
        if (!audioCtrl.isRecording()) {
          annRecordBtn.textContent = "🎙️ आवाज़ में टिप्पणी · Record Voice Feedback";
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
        state.notifyStatus("ऑडियो फ़ाइल जुड़ गई है। Feedback audio uploaded.");
      } catch (err) {
        state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
      }
    });

    composerCard.addEventListener("submit", async (evt) => {
      evt.preventDefault();
      if (!pendingSelection) {
        state.notifyStatus(
          "कृपया पहले ऊपर किसी पैराग्राफ पर 'इस पैराग्राफ पर बोलें' चुनें। Select a passage first.",
          true
        );
        return;
      }
      const noteText = noteInput.value.trim();
      if (!noteText && !pendingAnnAudio) {
        state.notifyStatus(
          "कृपया कुछ लिखें या आवाज़ में टिप्पणी रिकॉर्ड करें। Provide a note or voice feedback.",
          true
        );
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
          state.notifyStatus("आपकी टिप्पणी सहेजी गई है। Highlight & feedback saved.");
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

    // Expand Chapter Panel
    const expandCard = el("div", "card");
    expandCard.style.marginBottom = "1rem";
    const expandHdr = el("div", "section-header");
    expandHdr.appendChild(
      el("h3", null, "टिप्पणियों से नया रूप तैयार करें · Expand & Compile New Revision")
    );
    const expandBtn = el("button", "btn-primary btn-sm", "अध्याय संवारें · Expand Chapter");
    expandBtn.id = "expand-chapter-btn";
    expandBtn.type = "button";
    expandHdr.appendChild(expandBtn);
    expandCard.appendChild(expandHdr);

    const expandInstrGroup = el("div", "field-group");
    const expandInstrLabel = el(
      "label",
      null,
      "अतिरिक्त निर्देश (वैकल्पिक) · Optional Custom Instruction"
    );
    expandInstrLabel.htmlFor = "expand-instruction-input";
    const expandInstr = el("input");
    expandInstr.id = "expand-instruction-input";
    expandInstr.type = "text";
    expandInstr.style.width = "100%";
    expandInstr.placeholder =
      "जैसे: सुबह की चाय और आँगन का माहौल और विस्तार से लिखें... Optional custom instruction";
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
          state.notifyStatus(
            `अध्याय का नया संस्करण v${activeDetail.chapter.current_version} तैयार हो गया है। Chapter expanded to v${activeDetail.chapter.current_version}.`
          );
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

    // Annotations List
    const annSection = el("div", "card");
    annSection.id = "annotations-list";
    annSection.style.marginBottom = "1rem";
    annSection.appendChild(
      el("h3", null, `सहेजी गई टिप्पणियाँ · Annotations & Feedback (${(annotations || []).length})`)
    );
    if (!annotations || annotations.length === 0) {
      annSection.appendChild(
        el("p", "muted-text", "इस अध्याय पर अभी कोई टिप्पणी नहीं है। No highlights on this chapter yet.")
      );
    } else {
      const stack = el("div", "list-stack");
      stack.style.marginTop = "0.6rem";
      for (const ann of annotations) {
        const item = el("div", "card-white");
        item.dataset.annotationId = ann.id;
        const meta = el("div", "section-header");
        const pills = el("div", "pill-list");

        const intentBadge = el("span", "badge");
        intentBadge.appendChild(
          document.createTextNode(INTENT_LABELS[ann.intent] || ann.intent)
        );
        intentBadge.appendChild(el("span", "sr-only", ` ${ann.intent}`));
        pills.appendChild(intentBadge);

        const statusBadge = el(
          "span",
          ann.status === "applied" ? "badge badge-sage" : "badge badge-muted"
        );
        statusBadge.appendChild(
          document.createTextNode(ANN_STATUS_LABELS[ann.status] || ann.status)
        );
        statusBadge.appendChild(el("span", "sr-only", ` ${ann.status}`));
        pills.appendChild(statusBadge);

        pills.appendChild(
          el("span", "badge badge-muted", `[${ann.start_offset}..${ann.end_offset}]`)
        );
        meta.appendChild(pills);

        const itemActions = el("div", "form-actions");
        const exploreAnnBtn = el(
          "button",
          "btn-secondary btn-sm",
          "इस पर और बात करें · Explore This Further"
        );
        exploreAnnBtn.type = "button";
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
          const resolveBtn = el("button", "btn-ghost btn-sm", "✓ पूरा हुआ · Resolve");
          resolveBtn.type = "button";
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
                state.notifyStatus("टिप्पणी पूरी हो गई · Annotation marked as resolved.");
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

        item.appendChild(el("div", "quote-preview", ann.selected_quote));
        if (ann.note_text && ann.note_text.trim()) {
          const noteP = el("p", null, ann.note_text);
          noteP.style.margin = "0.45rem 0 0";
          item.appendChild(noteP);
        } else if (ann.audio_id) {
          const audioNote = el(
            "p",
            "muted-text",
            "[केवल आवाज़ में टिप्पणी · Audio-only feedback — बिना लिखित अनुवाद]"
          );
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

    // Linked Story Entries (Bidirectional + Timeline Reconciliation badge)
    const linkedCard = el("div", "card");
    linkedCard.appendChild(
      el(
        "h3",
        null,
        `जुड़ी हुई समयरेखा यादें · Linked Timeline Entries (${(storyEntries || []).length})`
      )
    );
    const entryStack = el("div", "list-stack");
    entryStack.style.marginTop = "0.5rem";
    for (const se of storyEntries || []) {
      const row = el("div", "card-white");
      const rHdr = el("div", "section-header");
      rHdr.appendChild(el("strong", null, se.title));
      const rPills = el("div", "pill-list");
      rPills.appendChild(el("span", "badge", formatEraLabel(se.era)));
      if (se.reconciled_revision_id) {
        const recBadge = el("span", "badge badge-sage");
        recBadge.appendChild(
          document.createTextNode("समयरेखा अद्यतन · Timeline Updated")
        );
        recBadge.appendChild(el("span", "sr-only", " DP-5 Reconciled"));
        rPills.appendChild(recBadge);
      }
      const goTimelineBtn = el("button", "btn-ghost btn-sm", "समयरेखा देखें · View on Timeline");
      goTimelineBtn.type = "button";
      goTimelineBtn.addEventListener("click", () => {
        setSubTab("timeline");
      });
      rPills.appendChild(goTimelineBtn);
      rHdr.appendChild(rPills);
      row.appendChild(rHdr);
      row.appendChild(el("p", "muted-text", se.narrative_text));
      entryStack.appendChild(row);
    }
    linkedCard.appendChild(entryStack);
    chapterMain.appendChild(linkedCard);
  }

  function renderTimelineView() {
    timelineView.replaceChildren();
    const filterBar = el("form", "inline-form");
    filterBar.style.marginBottom = "1rem";

    const eraGroup = el("div", "field-group");
    const eraLbl = el("label", null, "दौर के अनुसार · Filter by Era");
    eraLbl.htmlFor = "timeline-era-filter";
    const eraSelect = el("select");
    eraSelect.id = "timeline-era-filter";
    for (const [val, label] of [
      ["", "सभी दौर · All Eras"],
      ["bachpan", "बचपन · Bachpan"],
      ["youth", "जवानी · Youth"],
      ["career", "कामकाज · Career"],
      ["family", "परिवार · Family"],
      ["milestones", "ख़ास पड़ाव · Milestones"],
      ["reflections", "सोच और सीख · Reflections"],
    ]) {
      const opt = el("option", null, label);
      opt.value = val;
      eraSelect.appendChild(opt);
    }
    eraGroup.appendChild(eraLbl);
    eraGroup.appendChild(eraSelect);

    const topicGroup = el("div", "field-group");
    const topicLbl = el("label", null, "व्यक्ति, जगह या विषय · Filter by Topic / Person / Place");
    topicLbl.htmlFor = "timeline-topic-filter";
    const topicInput = el("input");
    topicInput.id = "timeline-topic-filter";
    topicInput.type = "text";
    topicInput.placeholder = "जैसे: नानी या लखनऊ · e.g. Nani or लखनऊ";
    topicGroup.appendChild(topicLbl);
    topicGroup.appendChild(topicInput);

    const applyBtn = el("button", "btn-secondary", "फ़िल्टर लगाएं · Apply Filter");
    applyBtn.id = "timeline-filter-btn";
    applyBtn.type = "submit";

    filterBar.appendChild(eraGroup);
    filterBar.appendChild(topicGroup);
    filterBar.appendChild(applyBtn);

    const listEl = el("div", "list-stack");
    listEl.id = "timeline-entries-list";

    function paintEntries(entries) {
      listEl.replaceChildren();
      if (!entries || entries.length === 0) {
        listEl.appendChild(
          el(
            "p",
            "muted-text",
            "अभी इस फ़िल्टर में कोई समयरेखा कहानी नहीं मिली। No timeline entries match."
          )
        );
        return;
      }
      for (const entry of entries) {
        const card = el("article", "timeline-item");
        const hdr = el("div", "section-header");
        const titleLeft = el("div");
        titleLeft.appendChild(el("strong", null, entry.title));
        const yearSpan = entry.year_start
          ? entry.year_end && entry.year_end !== entry.year_start
            ? ` (${entry.year_start}–${entry.year_end})`
            : ` (${entry.year_start})`
          : "";
        if (yearSpan) {
          titleLeft.appendChild(el("span", "muted-text", yearSpan));
        }

        const pills = el("div", "pill-list");
        pills.appendChild(el("span", "badge", formatEraLabel(entry.era)));
        if (entry.reconciled_revision_id) {
          pills.appendChild(
            el("span", "badge badge-sage", "तथ्य अद्यतन · Fact Reconciled")
          );
        }
        if (entry.chapter_id) {
          const openChBtn = el("button", "btn-ghost btn-sm", "अध्याय खोलें · Open Chapter");
          openChBtn.type = "button";
          openChBtn.addEventListener("click", () => {
            setSubTab("chapters");
            void loadChapter(entry.chapter_id);
          });
          pills.appendChild(openChBtn);
        }

        hdr.appendChild(titleLeft);
        hdr.appendChild(pills);
        card.appendChild(hdr);
        card.appendChild(el("p", null, entry.narrative_text));

        const tagPills = el("div", "pill-list");
        for (const p of entry.people_tags || []) {
          tagPills.appendChild(el("span", "badge badge-muted", `लोग · ${p}`));
        }
        for (const pl of entry.place_tags || []) {
          tagPills.appendChild(el("span", "badge badge-muted", `जगह · ${pl}`));
        }
        for (const t of entry.topic_tags || []) {
          tagPills.appendChild(el("span", "badge badge-muted", `#${t}`));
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
      renderChapterList();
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
      renderChapterList();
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
      state.notifyStatus(
        `${chapters.length} अध्याय और ${res.timeline_count} समयरेखा यादें तैयार हैं। Compiled ${chapters.length} chapters and ${res.timeline_count} timeline entries.`
      );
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
      const mime = fmt === "json" ? "application/json;charset=utf-8" : "text/markdown;charset=utf-8";
      const blob = new Blob([exported.content], { type: mime });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = exported.filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      state.notifyStatus(`फ़ाइल सहेजी गई · Exported ${exported.filename}.`);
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
      renderChapterList();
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
        renderChapterList();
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
    const recBtn = document.getElementById("annotation-record-btn");
    if (recBtn) {
      recBtn.textContent = "🎙️ आवाज़ में टिप्पणी · Record Voice Feedback";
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
      previewEl.textContent =
        "ऊपर किसी भी पैराग्राफ पर 'इस पैराग्राफ पर बोलें' दबाएं या माउस से कोई लाइन चुनें। Tap 'Comment on this paragraph' above or select a sentence.";
    }
    const offsetEl = document.getElementById("highlight-offset-badge");
    if (offsetEl) {
      offsetEl.textContent = "नीचे पैराग्राफ चुनें · Select passage above";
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
    teardownMedia,
    resetForProfileSwitch,
  };
}

