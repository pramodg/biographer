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
  getTimeline,
  listChapters,
  listRevisions,
  restoreRevision,
  searchStories,
  updateAnnotation,
  uploadAudio,
} from "./api.js";
import { createAudioController } from "./audio.js";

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

/**
 * Render prose strictly using DOM Text nodes and <mark> elements (INV-5, INV-6).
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

  container.replaceChildren();

  // Top Toolbar: Compile, Export, Search, Sub-tabs
  const toolbar = el("div", "book-toolbar");
  const leftTools = el("div", "form-actions");

  const compileBtn = el("button", "btn-primary", "Compile Book & Timeline");
  compileBtn.id = "compile-book-btn";
  compileBtn.type = "button";

  const exportMdBtn = el("button", "btn-secondary btn-sm", "Export Markdown");
  exportMdBtn.id = "export-md-btn";
  exportMdBtn.type = "button";

  const exportJsonBtn = el("button", "btn-secondary btn-sm", "Export JSON");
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
  searchInput.placeholder = "Search stories (e.g. Nani / नानी / Lucknow)...";
  const searchBtn = el("button", "btn-secondary btn-sm", "Search");
  searchBtn.id = "book-search-btn";
  searchBtn.type = "submit";
  const searchClearBtn = el("button", "btn-ghost btn-sm hidden", "Clear");
  searchClearBtn.id = "book-search-clear-btn";
  searchClearBtn.type = "button";
  searchForm.appendChild(searchInput);
  searchForm.appendChild(searchBtn);
  searchForm.appendChild(searchClearBtn);

  const subtabBar = el("div", "subtab-bar");
  const chaptersSubBtn = el("button", "subtab-btn active", "Thematic Chapters");
  chaptersSubBtn.id = "subtab-chapters-btn";
  chaptersSubBtn.type = "button";
  const timelineSubBtn = el("button", "subtab-btn", "Chronological Timeline");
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
  chapterSidebar.appendChild(el("h3", null, "Chapters"));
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
      el("h3", null, `Search Results for "${searchHits.query}" (${searchHits.hits.length})`)
    );
    searchPanel.appendChild(hdr);

    if (searchHits.hits.length === 0) {
      searchPanel.appendChild(el("p", "muted-text", "No matching story entries found."));
      return;
    }

    const stack = el("div", "list-stack");
    for (const hit of searchHits.hits) {
      const card = el("div", "card-white");
      const top = el("div", "section-header");
      top.appendChild(el("strong", null, hit.entry.title));
      const metaPills = el("div", "pill-list");
      metaPills.appendChild(el("span", "badge", hit.entry.era));
      if (hit.entry.chapter_id) {
        const jumpBtn = el("button", "btn-ghost btn-sm", "Open Chapter");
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
      el("h3", null, `Exported ${lastExport.format.toUpperCase()}: ${lastExport.filename}`)
    );
    const closeBtn = el("button", "btn-ghost btn-sm", "Dismiss");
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
          "No chapters compiled yet. Record interview turns, then click 'Compile Book & Timeline'."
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
          `${ch.era} · v${ch.current_version} · ${ch.pending_annotations_count} pending`
        )
      );
      btn.addEventListener("click", () => {
        void loadChapter(ch.id);
      });
      chapterListEl.appendChild(btn);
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
    if (endOffset <= startOffset) {
      return;
    }

    const contentChars = [...nfcContent];
    const selectedQuote = contentChars.slice(startOffset, endOffset).join("");
    if (!selectedQuote.trim()) {
      return;
    }
    pendingSelection = {
      start_offset: startOffset,
      end_offset: endOffset,
      selected_quote: selectedQuote,
      prefix_context: contentChars.slice(Math.max(0, startOffset - 24), startOffset).join(""),
      suffix_context: contentChars
        .slice(endOffset, Math.min(contentChars.length, endOffset + 24))
        .join(""),
    };

    const previewEl = document.getElementById("highlight-quote-preview");
    const offsetEl = document.getElementById("highlight-offset-badge");
    if (previewEl) {
      previewEl.textContent = selectedQuote;
    }
    if (offsetEl) {
      offsetEl.textContent = `code-points [${startOffset}..${endOffset}]`;
    }
  }

  function renderChapterDetail() {
    chapterMain.replaceChildren();
    if (!activeDetail) {
      chapterMain.appendChild(
        el("div", "card", "Select or compile a chapter to read, highlight, and revise.")
      );
      return;
    }

    const { chapter, revision, annotations, story_entries: storyEntries } = activeDetail;
    const nfcContent = String(revision.content || "").normalize("NFC");

    // Chapter Header & Revision Controls
    const headerCard = el("div", "card");
    headerCard.style.marginBottom = "1rem";

    const topRow = el("div", "section-header");
    const titleWrap = el("div");
    titleWrap.appendChild(el("h2", null, chapter.title));
    const badgeRow = el("div", "pill-list");
    badgeRow.style.marginTop = "0.3rem";
    badgeRow.appendChild(el("span", "badge", chapter.era));
    badgeRow.appendChild(el("span", "badge badge-sage", `Current v${chapter.current_version}`));
    badgeRow.appendChild(el("span", "badge badge-muted", revision.change_summary));
    titleWrap.appendChild(badgeRow);

    const exploreChapterBtn = el("button", "btn-secondary btn-sm", "Explore Chapter in Interview");
    exploreChapterBtn.id = "explore-chapter-btn";
    exploreChapterBtn.type = "button";
    exploreChapterBtn.addEventListener("click", () => {
      if (typeof state.openFocusedInterview === "function") {
        void state.openFocusedInterview({ focusChapterId: chapter.id });
      }
    });

    topRow.appendChild(titleWrap);
    topRow.appendChild(exploreChapterBtn);
    headerCard.appendChild(topRow);

    // Revision Selector + Diff + Restore
    const revRow = el("div", "form-actions");
    const revSelect = el("select");
    revSelect.id = "revision-select";
    revSelect.ariaLabel = "Select Chapter Revision";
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

    const diffBtn = el("button", "btn-ghost btn-sm", "Diff Selected vs Current");
    diffBtn.id = "diff-revisions-btn";
    diffBtn.type = "button";
    diffBtn.addEventListener("click", async () => {
      const fromVer = Number(revSelect.value || 1);
      const toVer = chapter.current_version;
      try {
        activeDiff = await diffRevisions(chapter.id, fromVer, toVer);
        renderDiffBox();
      } catch (err) {
        state.notifyStatus(`Diff failed: ${err.message}`, true);
      }
    });

    const restoreBtn = el("button", "btn-ghost btn-sm", "Restore Selected Revision");
    restoreBtn.id = "restore-revision-btn";
    restoreBtn.type = "button";
    restoreBtn.addEventListener("click", async () => {
      const targetVer = Number(revSelect.value || 1);
      try {
        activeDetail = await restoreRevision(chapter.id, targetVer, {
          expected_version: chapter.current_version,
          reason: `Restored v${targetVer} from Book UI`,
        });
        pendingSelection = null;
        activeDiff = null;
        await reloadAfterChapterChange(chapter.id);
        state.notifyStatus(
          `Restored v${targetVer} as new immutable revision v${activeDetail.chapter.current_version}.`
        );
      } catch (err) {
        state.notifyStatus(`Restore failed: ${err.message}`, true);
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
          `Diff v${activeDiff.from_version} -> v${activeDiff.to_version} (+${activeDiff.added_lines} / -${activeDiff.removed_lines})`
        )
      );
      const box = el("div", "diff-box");
      box.id = "revision-diff-box";
      if (!activeDiff.unified_diff || activeDiff.unified_diff.length === 0) {
        box.appendChild(el("div", "diff-line", "No textual differences between selected versions."));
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

    chapterMain.appendChild(headerCard);

    // Chapter Prose with DOM Text-node <mark> rendering
    const proseEl = el("article", "chapter-prose");
    proseEl.id = "chapter-prose";
    proseEl.dataset.revisionId = revision.id;

    const paragraphs = nfcContent.split("\n\n");
    let cpCursor = 0;
    for (const paraText of paragraphs) {
      const paraLen = [...paraText].length;
      const paraStart = cpCursor;
      const paraEnd = cpCursor + paraLen;

      const pEl = el("p", "chapter-para");
      pEl.dataset.cpStart = String(paraStart);
      pEl.dataset.cpEnd = String(paraEnd);

      const localAnns = (annotations || [])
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

      proseEl.appendChild(pEl);
      cpCursor = paraEnd + 2;
    }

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
    compHdr.appendChild(el("h3", null, "Highlight Passage & Attach Feedback"));
    const offsetBadge = el(
      "span",
      "badge badge-muted",
      pendingSelection
        ? `code-points [${pendingSelection.start_offset}..${pendingSelection.end_offset}]`
        : "Select passage text above"
    );
    offsetBadge.id = "highlight-offset-badge";
    compHdr.appendChild(offsetBadge);
    composerCard.appendChild(compHdr);

    const quotePreview = el(
      "div",
      "quote-preview",
      pendingSelection
        ? pendingSelection.selected_quote
        : "Drag-select any sentence in the chapter prose above to anchor your highlight."
    );
    quotePreview.id = "highlight-quote-preview";
    quotePreview.style.marginBottom = "0.7rem";
    composerCard.appendChild(quotePreview);

    const fieldsGrid = el("div", "grid-2");
    const intentGroup = el("div", "field-group");
    const intentLabel = el("label", null, "Feedback Intent");
    intentLabel.htmlFor = "annotation-intent";
    const intentSelect = el("select");
    intentSelect.id = "annotation-intent";
    for (const [val, label] of [
      ["expand", "Expand (add depth & warmth)"],
      ["correct_fact", "Correct Fact (reconciles Timeline)"],
      ["change_tone", "Change Tone"],
      ["add_detail", "Add Detail"],
      ["praise", "Praise / Keep As-Is"],
    ]) {
      const opt = el("option", null, label);
      opt.value = val;
      intentSelect.appendChild(opt);
    }
    intentGroup.appendChild(intentLabel);
    intentGroup.appendChild(intentSelect);

    const noteGroup = el("div", "field-group");
    const noteLabel = el("label", null, "Text Note (optional if attaching voice feedback)");
    noteLabel.htmlFor = "annotation-note-input";
    const noteInput = el("textarea");
    noteInput.id = "annotation-note-input";
    noteInput.rows = 2;
    noteInput.placeholder = "Describe what to expand, correct, or refine...";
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
      annAudioPreview.appendChild(el("span", "badge badge-sage", "Feedback audio ready"));
      const player = document.createElement("audio");
      player.controls = true;
      player.preload = "metadata";
      player.src = pendingAnnAudio.playback_url;
      const clearBtn = el("button", "btn-ghost btn-sm", "Remove Audio");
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

    const annRecordBtn = el("button", "btn-secondary btn-sm", "Record Voice Feedback");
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

    const annUploadBtn = el("button", "btn-ghost btn-sm", "Upload Audio Feedback");
    annUploadBtn.id = "annotation-upload-audio-btn";
    annUploadBtn.type = "button";

    const saveAnnBtn = el("button", "btn-primary btn-sm", "Save Highlight");
    saveAnnBtn.id = "save-annotation-btn";
    saveAnnBtn.type = "submit";

    annRecordBtn.addEventListener("click", async () => {
      if (!state.profileId) {
        return;
      }
      try {
        if (!audioCtrl.isRecording()) {
          await audioCtrl.startRecording({ enableSpeechCaption: false });
          annRecordBtn.textContent = "Stop Voice Feedback";
          annRecordBtn.classList.add("btn-recording");
        } else {
          annRecordBtn.disabled = true;
          const rec = await audioCtrl.stopRecording();
          annRecordBtn.textContent = "Record Voice Feedback";
          annRecordBtn.classList.remove("btn-recording");
          annRecordBtn.disabled = false;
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
            state.notifyStatus("Annotation voice feedback uploaded.");
          }
        }
      } catch (err) {
        annRecordBtn.textContent = "Record Voice Feedback";
        annRecordBtn.classList.remove("btn-recording");
        annRecordBtn.disabled = false;
        state.notifyStatus(`Feedback audio error: ${err.message}`, true);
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
        state.notifyStatus("Feedback audio uploaded.");
      } catch (err) {
        state.notifyStatus(`Audio upload error: ${err.message}`, true);
      }
    });

    composerCard.addEventListener("submit", async (evt) => {
      evt.preventDefault();
      if (!pendingSelection) {
        state.notifyStatus("Select a passage inside the chapter prose first.", true);
        return;
      }
      const noteText = noteInput.value.trim();
      if (!noteText && !pendingAnnAudio) {
        state.notifyStatus("Provide a text note or voice feedback for this highlight.", true);
        return;
      }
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
        pendingSelection = null;
        pendingAnnAudio = null;
        noteInput.value = "";
        await reloadAfterChapterChange(chapter.id);
        state.notifyStatus("Highlight & feedback saved.");
      } catch (err) {
        state.notifyStatus(`Could not save highlight: ${err.message}`, true);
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
    expandHdr.appendChild(el("h3", null, "Expand & Compile New Revision"));
    const expandBtn = el("button", "btn-primary btn-sm", "Expand Chapter");
    expandBtn.id = "expand-chapter-btn";
    expandBtn.type = "button";
    expandHdr.appendChild(expandBtn);
    expandCard.appendChild(expandHdr);

    const expandInstr = el("input");
    expandInstr.id = "expand-instruction-input";
    expandInstr.type = "text";
    expandInstr.style.width = "100%";
    expandInstr.placeholder = "Optional custom instruction (e.g. weave in sensory details)...";
    expandCard.appendChild(expandInstr);

    expandBtn.addEventListener("click", async () => {
      expandBtn.disabled = true;
      try {
        activeDetail = await expandChapter(chapter.id, {
          expected_version: chapter.current_version,
          custom_instruction: expandInstr.value.trim() || null,
        });
        expandInstr.value = "";
        pendingSelection = null;
        activeDiff = null;
        await reloadAfterChapterChange(chapter.id);
        state.notifyStatus(
          `Chapter expanded to immutable revision v${activeDetail.chapter.current_version}.`
        );
      } catch (err) {
        state.notifyStatus(`Expand failed: ${err.message}`, true);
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
      el("h3", null, `Annotations & Feedback (${(annotations || []).length})`)
    );
    if (!annotations || annotations.length === 0) {
      annSection.appendChild(el("p", "muted-text", "No highlights on this chapter yet."));
    } else {
      const stack = el("div", "list-stack");
      stack.style.marginTop = "0.6rem";
      for (const ann of annotations) {
        const item = el("div", "card-white");
        item.dataset.annotationId = ann.id;
        const meta = el("div", "section-header");
        const pills = el("div", "pill-list");
        pills.appendChild(el("span", "badge", ann.intent));
        pills.appendChild(
          el(
            "span",
            ann.status === "applied" ? "badge badge-sage" : "badge badge-muted",
            ann.status
          )
        );
        pills.appendChild(
          el("span", "badge badge-muted", `[${ann.start_offset}..${ann.end_offset}]`)
        );
        meta.appendChild(pills);

        const itemActions = el("div", "form-actions");
        const exploreAnnBtn = el("button", "btn-secondary btn-sm", "Explore This Further");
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
          const resolveBtn = el("button", "btn-ghost btn-sm", "Resolve");
          resolveBtn.type = "button";
          resolveBtn.addEventListener("click", async () => {
            resolveBtn.disabled = true;
            try {
              await updateAnnotation(ann.id, { status: "resolved" });
              await reloadAfterChapterChange(chapter.id);
              state.notifyStatus("Annotation marked as resolved.");
            } catch (err) {
              state.notifyStatus(`Could not resolve annotation: ${err.message}`, true);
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
            "[Audio-only feedback — no transcript fabricated]"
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

    // Linked Story Entries (Bidirectional + DP-5 Reconciliation badge)
    const linkedCard = el("div", "card");
    linkedCard.appendChild(
      el("h3", null, `Linked Timeline Entries (${(storyEntries || []).length})`)
    );
    const entryStack = el("div", "list-stack");
    entryStack.style.marginTop = "0.5rem";
    for (const se of storyEntries || []) {
      const row = el("div", "card-white");
      const rHdr = el("div", "section-header");
      rHdr.appendChild(el("strong", null, se.title));
      const rPills = el("div", "pill-list");
      rPills.appendChild(el("span", "badge", se.era));
      if (se.reconciled_revision_id) {
        rPills.appendChild(el("span", "badge badge-sage", "DP-5 Reconciled"));
      }
      const goTimelineBtn = el("button", "btn-ghost btn-sm", "View on Timeline");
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
    const eraLbl = el("label", null, "Filter by Era");
    eraLbl.htmlFor = "timeline-era-filter";
    const eraSelect = el("select");
    eraSelect.id = "timeline-era-filter";
    for (const [val, label] of [
      ["", "All Eras"],
      ["bachpan", "Bachpan"],
      ["youth", "Youth"],
      ["career", "Career"],
      ["family", "Family"],
      ["milestones", "Milestones"],
      ["reflections", "Reflections"],
    ]) {
      const opt = el("option", null, label);
      opt.value = val;
      eraSelect.appendChild(opt);
    }
    eraGroup.appendChild(eraLbl);
    eraGroup.appendChild(eraSelect);

    const topicGroup = el("div", "field-group");
    const topicLbl = el("label", null, "Filter by Topic / Person / Place");
    topicLbl.htmlFor = "timeline-topic-filter";
    const topicInput = el("input");
    topicInput.id = "timeline-topic-filter";
    topicInput.type = "text";
    topicInput.placeholder = "e.g. Nani or लखनऊ";
    topicGroup.appendChild(topicLbl);
    topicGroup.appendChild(topicInput);

    const applyBtn = el("button", "btn-secondary", "Apply Filter");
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
            "No timeline entries match. Compile your interview stories first."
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
        pills.appendChild(el("span", "badge", entry.era));
        if (entry.reconciled_revision_id) {
          pills.appendChild(el("span", "badge badge-sage", "Fact Reconciled"));
        }
        if (entry.chapter_id) {
          const openChBtn = el("button", "btn-ghost btn-sm", "Open Chapter");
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
          tagPills.appendChild(el("span", "badge badge-muted", `person: ${p}`));
        }
        for (const pl of entry.place_tags || []) {
          tagPills.appendChild(el("span", "badge badge-muted", `place: ${pl}`));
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
        state.notifyStatus(`Timeline filter failed: ${err.message}`, true);
      }
    });

    timelineView.appendChild(filterBar);
    timelineView.appendChild(listEl);
    paintEntries(timelineEntries);
  }

  async function loadChapter(chapterId) {
    if (!chapterId) {
      activeChapterId = null;
      activeDetail = null;
      revisions = [];
      renderChapterList();
      renderChapterDetail();
      return;
    }
    try {
      activeChapterId = chapterId;
      const [detail, revList] = await Promise.all([
        getChapterDetail(chapterId),
        listRevisions(chapterId),
      ]);
      activeDetail = detail;
      revisions = revList || [];
      pendingSelection = null;
      renderChapterList();
      renderChapterDetail();
    } catch (err) {
      state.notifyStatus(`Failed to load chapter: ${err.message}`, true);
    }
  }

  async function reloadAfterChapterChange(chapterId) {
    if (!state.profileId) {
      return;
    }
    const [chList, tlRes] = await Promise.all([
      listChapters(state.profileId),
      getTimeline(state.profileId),
    ]);
    chapters = chList || [];
    timelineEntries = tlRes.entries || [];
    await loadChapter(chapterId);
    renderTimelineView();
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
    compileBtn.disabled = true;
    try {
      const res = await compileBook(state.profileId, {});
      chapters = res.chapters || [];
      const tlRes = await getTimeline(state.profileId);
      timelineEntries = tlRes.entries || [];
      if (chapters.length > 0) {
        const targetId = chapters.some((c) => c.id === activeChapterId)
          ? activeChapterId
          : chapters[0].id;
        await loadChapter(targetId);
      } else {
        await loadChapter(null);
      }
      renderTimelineView();
      state.notifyStatus(
        `Compiled ${chapters.length} chapters and ${res.timeline_count} timeline entries.`
      );
    } catch (err) {
      state.notifyStatus(`Book compilation failed: ${err.message}`, true);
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
      state.notifyStatus(`Exported ${exported.filename}.`);
    } catch (err) {
      state.notifyStatus(`Export failed: ${err.message}`, true);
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
      state.notifyStatus(`Search failed: ${err.message}`, true);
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
      chapters = chList || [];
      timelineEntries = tlRes.entries || [];
      const stillValid = chapters.some((c) => c.id === activeChapterId);
      if (stillValid && activeChapterId) {
        await loadChapter(activeChapterId);
      } else if (chapters.length > 0) {
        await loadChapter(chapters[0].id);
      } else {
        await loadChapter(null);
      }
      renderTimelineView();
    } catch (err) {
      state.notifyStatus(`Could not load book data: ${err.message}`, true);
    }
  }

  return {
    refresh,
    // [A-TEAM-STUB:M7]
    teardownMedia() {},
    // [A-TEAM-STUB:M7]
    resetForProfileSwitch() {},
  };
}
