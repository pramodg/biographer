/**
 * Memory Graph & Session Goals inspector UI controller (M7-book-memory-settings).
 */

import {
  createMemory,
  deleteMemory,
  getMemoryProvenance,
  getNextSessionPreview,
  listMemories,
  updateMemory,
} from "./api.js";
import {
  PROVENANCE_LABELS,
  formatEraLabel,
  formatFriendlyError,
  formatMemoryTypeLabel,
  formatMemoryValenceLabel,
  formatProvenanceSourceLabel,
  formatStatusLabel,
  formatTimestampUtc,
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

const ITEM_TYPES = [
  "person",
  "place",
  "era",
  "theme",
  "sensory_cue",
  "open_thread",
  "style_pref",
];

const STATUSES = ["active", "explored", "resolved", "deferred", "archived"];
const ERAS = ["", "bachpan", "youth", "career", "family", "milestones", "reflections"];

function renderMemoryProvenanceSources(drawerEl, sources) {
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
    const itemEl = el("div", "provenance-source-item");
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
    itemEl.appendChild(meta);

    if (rec.source_quote && String(rec.source_quote).trim()) {
      const qEl = el("blockquote", "provenance-quote", String(rec.source_quote).trim());
      qEl.setAttribute("data-user-content", "true");
      itemEl.appendChild(qEl);
    }
    if (rec.audio_playback_url) {
      const audioBox = el("div", "provenance-audio");
      const audioEl = document.createElement("audio");
      audioEl.controls = true;
      audioEl.preload = "metadata";
      audioEl.src = rec.audio_playback_url;
      audioBox.appendChild(audioEl);
      itemEl.appendChild(audioBox);
    }
    drawerEl.appendChild(itemEl);
  }
}

export function mountMemoryView(container, state) {
  let items = [];
  let preview = null;
  let filterType = "";
  let filterStatus = "";

  function notifyKey(key, vars = null, isError = false) {
    if (typeof state.notifyStatusKey === "function") {
      state.notifyStatusKey(key, vars, isError);
    } else {
      state.notifyStatus(t(key, vars), isError);
    }
  }

  container.replaceChildren();

  // Next Session Goal Preview Card
  const previewCard = el("section", "goal-banner");
  previewCard.id = "memory-next-session-preview";
  previewCard.setAttribute("data-user-content", "true");
  previewCard.style.marginBottom = "1rem";
  container.appendChild(previewCard);

  // Collapsed Add Memory Disclosure (<details id="memory-add-details">)
  const addDetails = document.createElement("details");
  addDetails.id = "memory-add-details";
  addDetails.className = "memory-add-details";

  const addSummary = el("summary");
  setI18n(addSummary, "memory.addDetailsSummary");
  addDetails.appendChild(addSummary);

  const addCard = el("form");
  addCard.id = "memory-add-form";

  const addGrid = el("div", "inline-form");
  addGrid.style.marginTop = "0.6rem";

  const typeGroup = el("div", "field-group");
  const typeLbl = el("label");
  typeLbl.htmlFor = "memory-add-type";
  setI18n(typeLbl, "memory.typeLabel");
  const typeSel = el("select");
  typeSel.id = "memory-add-type";
  for (const itemType of ITEM_TYPES) {
    const opt = el("option", null, formatMemoryTypeLabel(itemType));
    opt.value = itemType;
    opt.dataset.memType = itemType;
    typeSel.appendChild(opt);
  }
  typeGroup.appendChild(typeLbl);
  typeGroup.appendChild(typeSel);

  const labelGroup = el("div", "field-group field-grow");
  const labelLbl = el("label");
  labelLbl.htmlFor = "memory-add-label";
  setI18n(labelLbl, "memory.labelLabel");
  const labelInput = el("input");
  labelInput.id = "memory-add-label";
  labelInput.type = "text";
  labelInput.required = true;
  labelInput.maxLength = 240;
  setI18nPlaceholder(labelInput, "memory.labelPlaceholder");
  labelGroup.appendChild(labelLbl);
  labelGroup.appendChild(labelInput);

  const eraGroup = el("div", "field-group");
  const eraLbl = el("label");
  eraLbl.htmlFor = "memory-add-era";
  setI18n(eraLbl, "memory.eraLabel");
  const eraSel = el("select");
  eraSel.id = "memory-add-era";
  for (const er of ERAS) {
    const opt = el("option", null, formatEraLabel(er));
    opt.value = er;
    opt.dataset.era = er;
    eraSel.appendChild(opt);
  }
  eraGroup.appendChild(eraLbl);
  eraGroup.appendChild(eraSel);

  const valGroup = el("div", "field-group");
  const valLbl = el("label");
  valLbl.htmlFor = "memory-add-valence";
  setI18n(valLbl, "memory.valenceLabel");
  const valInput = el("input");
  valInput.id = "memory-add-valence";
  valInput.type = "text";
  valInput.value = "warm";
  valInput.maxLength = 60;
  valGroup.appendChild(valLbl);
  valGroup.appendChild(valInput);

  const addBtn = el("button", "btn-primary");
  addBtn.id = "memory-add-btn";
  addBtn.type = "submit";
  setI18n(addBtn, "memory.addBtn");

  addGrid.appendChild(typeGroup);
  addGrid.appendChild(labelGroup);
  addGrid.appendChild(eraGroup);
  addGrid.appendChild(valGroup);
  addGrid.appendChild(addBtn);
  addCard.appendChild(addGrid);
  addDetails.appendChild(addCard);
  container.appendChild(addDetails);

  // Clean Filter Bar
  const filterRow = el("div", "memory-filter-bar");
  const fTypeGroup = el("div", "field-group");
  const fTypeLbl = el("label");
  fTypeLbl.htmlFor = "memory-filter-type";
  setI18n(fTypeLbl, "memory.filterTypeLabel");
  const fTypeSel = el("select");
  fTypeSel.id = "memory-filter-type";
  const allTypesOpt = el("option");
  allTypesOpt.value = "";
  setI18n(allTypesOpt, "memory.allTypes");
  fTypeSel.appendChild(allTypesOpt);
  for (const itemType of ITEM_TYPES) {
    const opt = el("option", null, formatMemoryTypeLabel(itemType));
    opt.value = itemType;
    opt.dataset.memType = itemType;
    fTypeSel.appendChild(opt);
  }
  fTypeGroup.appendChild(fTypeLbl);
  fTypeGroup.appendChild(fTypeSel);

  const fStatusGroup = el("div", "field-group");
  const fStatusLbl = el("label");
  fStatusLbl.htmlFor = "memory-filter-status";
  setI18n(fStatusLbl, "memory.filterStatusLabel");
  const fStatusSel = el("select");
  fStatusSel.id = "memory-filter-status";
  const allStatusesOpt = el("option");
  allStatusesOpt.value = "";
  setI18n(allStatusesOpt, "memory.allStatuses");
  fStatusSel.appendChild(allStatusesOpt);
  for (const st of STATUSES) {
    const opt = el("option", null, formatStatusLabel(st));
    opt.value = st;
    opt.dataset.memStatus = st;
    fStatusSel.appendChild(opt);
  }
  fStatusGroup.appendChild(fStatusLbl);
  fStatusGroup.appendChild(fStatusSel);

  filterRow.appendChild(fTypeGroup);
  filterRow.appendChild(fStatusGroup);
  container.appendChild(filterRow);

  // Memory Items Container (calm flat hairline rows)
  const listEl = el("div", "list-stack");
  listEl.id = "memory-items-list";
  container.appendChild(listEl);

  function renderPreview() {
    previewCard.replaceChildren();
    if (!preview) {
      const emptyTitle = el("h3");
      setI18n(emptyTitle, "memory.nextPlanEmptyTitle");
      const emptyBody = el("p", "muted-text");
      setI18n(emptyBody, "memory.nextPlanEmptyBody");
      previewCard.appendChild(emptyTitle);
      previewCard.appendChild(emptyBody);
      return;
    }

    const planTitle = el("h3");
    setI18n(planTitle, "memory.nextPlanTitle", { num: preview.session_number });
    previewCard.appendChild(planTitle);

    const goalDiv = el("div");
    goalDiv.setAttribute("data-user-content", "true");
    setI18n(goalDiv, "memory.goalLine", { goal: preview.session_goal });
    previewCard.appendChild(goalDiv);

    const hookP = el("div", "muted-text");
    hookP.setAttribute("data-user-content", "true");
    hookP.style.marginTop = "0.25rem";
    setI18n(hookP, "memory.hookLine", { hook: preview.opening_hook });
    previewCard.appendChild(hookP);

    const skippedP = el("div", "muted-text");
    skippedP.style.marginTop = "0.25rem";
    setI18n(skippedP, "memory.skippedDeferred", {
      count: preview.skipped_deferred_count,
    });
    previewCard.appendChild(skippedP);

    if (Array.isArray(preview.adaptive_suggestions) && preview.adaptive_suggestions.length > 0) {
      const sugLine = el("div", "muted-text", preview.adaptive_suggestions.join(" — "));
      sugLine.setAttribute("data-user-content", "true");
      sugLine.style.marginTop = "0.2rem";
      previewCard.appendChild(sugLine);
    }
  }

  function formatRowMetaSummary(item) {
    const parts = [
      formatMemoryTypeLabel(item.item_type),
      t("memory.mentionsBadge", { count: item.mention_count }),
    ];
    if (item.era) {
      parts.push(formatEraLabel(item.era));
    }
    if (item.emotional_valence) {
      parts.push(formatMemoryValenceLabel(item.emotional_valence));
    }
    return parts.join(" — ");
  }

  function renderList() {
    listEl.replaceChildren();
    if (!items || items.length === 0) {
      const emptyP = el("p", "muted-text");
      setI18n(emptyP, "memory.emptyList");
      listEl.appendChild(emptyP);
      return;
    }
    for (const item of items) {
      const card = el("article", "card-white memory-row");
      card.dataset.memoryId = item.id;

      const hdr = el("div", "section-header");
      const titleGroup = el("div");

      const titleRow = el("div", "form-actions");
      const labelEl = el("strong", "memory-label", item.label);
      labelEl.setAttribute("data-user-content", "true");
      titleRow.appendChild(labelEl);

      // Strictly <= 1 visible pill badge per memory row (status pill only)
      const statusBadge = el(
        "span",
        item.status === "deferred" || item.status === "archived"
          ? "badge badge-muted"
          : "badge badge-sage"
      );
      statusBadge.dataset.memStatus = String(item.status || "");
      statusBadge.appendChild(document.createTextNode(formatStatusLabel(item.status)));
      statusBadge.appendChild(el("span", "sr-only", ` ${item.status}`));
      titleRow.appendChild(statusBadge);
      titleGroup.appendChild(titleRow);

      // Calm single-line metadata summary + preserved .sr-only test hooks
      const metaLine = el("div", "muted-text");
      metaLine.style.marginTop = "0.2rem";
      const metaVisible = el("span", null, formatRowMetaSummary(item));
      metaVisible.dataset.metaSummary = "1";
      metaLine.appendChild(metaVisible);
      metaLine.appendChild(el("span", "sr-only", ` ${item.item_type}`));
      metaLine.appendChild(el("span", "sr-only", ` mentions: ${item.mention_count}`));
      metaLine.appendChild(el("span", "sr-only", ` key: ${item.canonical_key}`));
      if (item.emotional_valence) {
        metaLine.appendChild(el("span", "sr-only", ` ${item.emotional_valence}`));
      }
      titleGroup.appendChild(metaLine);

      const actions = el("div", "form-actions");

      const editBtn = el("button", "btn-ghost btn-sm");
      editBtn.type = "button";
      setI18n(editBtn, "memory.editBtn");

      const resolveBtn = el("button", "btn-secondary btn-sm");
      resolveBtn.type = "button";
      setI18n(resolveBtn, "memory.resolveBtn");

      const deferBtn = el("button", "btn-ghost btn-sm");
      deferBtn.type = "button";
      setI18n(deferBtn, "memory.deferBtn");

      const activateBtn = el("button", "btn-ghost btn-sm");
      activateBtn.type = "button";
      setI18n(activateBtn, "memory.activateBtn");

      const delBtn = el("button", "btn-danger btn-sm");
      delBtn.type = "button";
      delBtn.setAttribute("aria-expanded", "false");
      setI18n(delBtn, "memory.deleteBtn");

      resolveBtn.addEventListener("click", async () => {
        await changeStatus(item.id, "resolved");
      });
      deferBtn.addEventListener("click", async () => {
        await changeStatus(item.id, "deferred");
      });
      activateBtn.addEventListener("click", async () => {
        await changeStatus(item.id, "active");
      });

      actions.appendChild(editBtn);
      if (item.status !== "resolved") {
        actions.appendChild(resolveBtn);
      }
      if (item.status !== "deferred") {
        actions.appendChild(deferBtn);
      }
      if (item.status !== "active") {
        actions.appendChild(activateBtn);
      }
      actions.appendChild(delBtn);

      hdr.appendChild(titleGroup);
      hdr.appendChild(actions);
      card.appendChild(hdr);

      // Inline 2-step Safe Delete confirmation bar (unique button[aria-expanded] on delBtn)
      const safeDeleteBar = el("div", "safe-delete-confirm hidden");
      safeDeleteBar.setAttribute("role", "alertdialog");
      safeDeleteBar.setAttribute(
        "aria-label",
        t("memory.confirmDeleteAria", { label: item.label })
      );
      safeDeleteBar.dataset.label = item.label;

      const confirmPrompt = el(
        "span",
        "muted-text",
        t("memory.confirmDeletePrompt", { label: item.label })
      );
      confirmPrompt.dataset.confirmPrompt = "1";
      confirmPrompt.setAttribute("data-user-content", "true");

      const confirmActions = el("div", "form-actions");
      const confirmDelBtn = el("button", "btn-danger btn-sm");
      confirmDelBtn.type = "button";
      setI18n(confirmDelBtn, "memory.confirmDeleteBtn");

      const cancelDelBtn = el("button", "btn-ghost btn-sm");
      cancelDelBtn.type = "button";
      setI18n(cancelDelBtn, "memory.cancelBtn");

      confirmActions.appendChild(confirmDelBtn);
      confirmActions.appendChild(cancelDelBtn);
      safeDeleteBar.appendChild(confirmPrompt);
      safeDeleteBar.appendChild(confirmActions);

      const safeDomId = String(item.id).replace(/[^a-zA-Z0-9_-]/g, "");
      const editForm = el("form", "inline-form hidden");
      editForm.style.marginTop = "0.65rem";

      delBtn.addEventListener("click", () => {
        editForm.classList.add("hidden");
        const willShow = safeDeleteBar.classList.contains("hidden");
        safeDeleteBar.classList.toggle("hidden", !willShow);
        delBtn.setAttribute("aria-expanded", willShow ? "true" : "false");
        if (willShow && typeof cancelDelBtn.focus === "function") {
          cancelDelBtn.focus();
        }
      });

      cancelDelBtn.addEventListener("click", () => {
        safeDeleteBar.classList.add("hidden");
        delBtn.setAttribute("aria-expanded", "false");
      });

      confirmDelBtn.addEventListener("click", async () => {
        if (!state.profileId) {
          return;
        }
        confirmDelBtn.disabled = true;
        cancelDelBtn.disabled = true;
        try {
          await deleteMemory(state.profileId, item.id);
          await refresh();
          notifyKey("memory.statusDeleted", { label: item.label });
        } catch (err) {
          confirmDelBtn.disabled = false;
          cancelDelBtn.disabled = false;
          state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
        }
      });

      card.appendChild(safeDeleteBar);

      if (item.aliases && item.aliases.length > 0) {
        const aliasLine = el(
          "div",
          "muted-text memory-aliases",
          t("memory.relatedNames", { names: item.aliases.join(", ") })
        );
        aliasLine.setAttribute("data-user-content", "true");
        aliasLine.dataset.aliases = item.aliases.join(", ");
        aliasLine.style.marginTop = "0.35rem";
        card.appendChild(aliasLine);
      }

      const editLabelGroup = el("div", "field-group field-grow");
      const editLabelLbl = el("label");
      const editLabelId = `memory-edit-label-${safeDomId}`;
      editLabelLbl.htmlFor = editLabelId;
      setI18n(editLabelLbl, "memory.labelLabel");
      const eLabel = el("input");
      eLabel.id = editLabelId;
      eLabel.type = "text";
      eLabel.value = item.label;
      eLabel.required = true;
      editLabelGroup.appendChild(editLabelLbl);
      editLabelGroup.appendChild(eLabel);

      const editValGroup = el("div", "field-group");
      const editValLbl = el("label");
      const editValId = `memory-edit-valence-${safeDomId}`;
      editValLbl.htmlFor = editValId;
      setI18n(editValLbl, "memory.valenceLabel");
      const eValence = el("input");
      eValence.id = editValId;
      eValence.type = "text";
      eValence.value = item.emotional_valence || "neutral";
      editValGroup.appendChild(editValLbl);
      editValGroup.appendChild(eValence);

      const editActions = el("div", "form-actions");
      const eSave = el("button", "btn-primary btn-sm");
      eSave.type = "submit";
      setI18n(eSave, "memory.saveBtn");
      const eCancel = el("button", "btn-ghost btn-sm");
      eCancel.type = "button";
      setI18n(eCancel, "memory.cancelBtn");
      editActions.appendChild(eSave);
      editActions.appendChild(eCancel);

      editBtn.addEventListener("click", () => {
        safeDeleteBar.classList.add("hidden");
        delBtn.setAttribute("aria-expanded", "false");
        editForm.classList.toggle("hidden");
      });
      eCancel.addEventListener("click", () => {
        editForm.classList.add("hidden");
      });
      editForm.addEventListener("submit", async (evt) => {
        evt.preventDefault();
        if (!state.profileId) {
          return;
        }
        try {
          await updateMemory(state.profileId, item.id, {
            label: eLabel.value.trim(),
            emotional_valence: eValence.value.trim(),
          });
          await refresh();
          notifyKey("memory.statusUpdated");
        } catch (err) {
          state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
        }
      });

      editForm.appendChild(editLabelGroup);
      editForm.appendChild(editValGroup);
      editForm.appendChild(editActions);
      card.appendChild(editForm);

      const provDetails = el("details", "provenance-details");
      const provSummary = el("summary", null, PROVENANCE_LABELS.summary_toggle);
      const provDrawer = el("div", "provenance-drawer");
      provDrawer.setAttribute("data-user-content", "true");
      provDetails.appendChild(provSummary);
      provDetails.appendChild(provDrawer);

      let provLoaded = false;
      let provLoading = false;
      provDetails.addEventListener("toggle", async () => {
        if (!provDetails.open || provLoaded || provLoading || !state.profileId) {
          return;
        }
        const reqProfileId = state.profileId;
        provLoading = true;
        provDrawer.replaceChildren(el("p", "muted-text", t("interview.loading")));
        try {
          const provRes = await getMemoryProvenance(reqProfileId, item.id);
          if (!provDetails.isConnected || state.profileId !== reqProfileId) {
            return;
          }
          provLoaded = true;
          renderMemoryProvenanceSources(provDrawer, provRes?.sources || []);
        } catch (err) {
          if (!provDetails.isConnected || state.profileId !== reqProfileId) {
            return;
          }
          provDrawer.replaceChildren(
            el("p", "muted-text", formatFriendlyError(err?.code, err?.message))
          );
        } finally {
          provLoading = false;
        }
      });
      card.appendChild(provDetails);

      listEl.appendChild(card);
    }
  }

  async function changeStatus(itemId, status) {
    if (!state.profileId) {
      return;
    }
    try {
      await updateMemory(state.profileId, itemId, { status });
      await refresh();
      notifyKey("memory.statusChanged", { status: formatStatusLabel(status) });
    } catch (err) {
      state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
    }
  }

  addCard.addEventListener("submit", async (evt) => {
    evt.preventDefault();
    if (!state.profileId) {
      return;
    }
    const label = labelInput.value.trim();
    if (!label) {
      return;
    }
    addBtn.disabled = true;
    try {
      await createMemory(state.profileId, {
        item_type: typeSel.value,
        label,
        era: eraSel.value || null,
        emotional_valence: valInput.value.trim() || "neutral",
        status: "active",
      });
      labelInput.value = "";
      addDetails.open = false;
      await refresh();
      notifyKey("memory.statusAdded", { label });
    } catch (err) {
      state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
    } finally {
      addBtn.disabled = false;
    }
  });

  fTypeSel.addEventListener("change", () => {
    filterType = fTypeSel.value;
    void refresh();
  });

  fStatusSel.addEventListener("change", () => {
    filterStatus = fStatusSel.value;
    void refresh();
  });

  /**
   * Non-destructive in-place i18n patching (INV-6):
   * Preserves unsaved add/edit inputs, #memory-add-details.open, open .provenance-details,
   * and open .safe-delete-confirm dialogs without calling replaceChildren() on #memory-items-list.
   */
  function applyI18n() {
    for (const opt of container.querySelectorAll("option[data-mem-type]")) {
      opt.textContent = formatMemoryTypeLabel(opt.dataset.memType);
    }
    for (const opt of container.querySelectorAll("option[data-era]")) {
      opt.textContent = formatEraLabel(opt.dataset.era);
    }
    for (const opt of container.querySelectorAll("option[data-mem-status]")) {
      opt.textContent = formatStatusLabel(opt.dataset.memStatus);
    }

    const itemMap = new Map((items || []).map((it) => [String(it.id), it]));
    for (const card of listEl.querySelectorAll(".memory-row")) {
      const item = itemMap.get(String(card.dataset.memoryId || ""));
      if (item) {
        const statusBadge = card.querySelector("[data-mem-status]");
        if (statusBadge) {
          updateBadgeLabelKeepingSrOnly(statusBadge, formatStatusLabel(item.status));
        }
        const metaVisible = card.querySelector("[data-meta-summary='1']");
        if (metaVisible) {
          metaVisible.textContent = formatRowMetaSummary(item);
        }
      }
      const confirmBar = card.querySelector(".safe-delete-confirm");
      if (confirmBar && confirmBar.dataset.label !== undefined) {
        confirmBar.setAttribute(
          "aria-label",
          t("memory.confirmDeleteAria", { label: confirmBar.dataset.label })
        );
        const promptEl = confirmBar.querySelector("[data-confirm-prompt='1']");
        if (promptEl) {
          promptEl.textContent = t("memory.confirmDeletePrompt", {
            label: confirmBar.dataset.label,
          });
        }
      }
      const aliasEl = card.querySelector(".memory-aliases");
      if (aliasEl && aliasEl.dataset.aliases) {
        aliasEl.textContent = t("memory.relatedNames", { names: aliasEl.dataset.aliases });
      }
      const provSummary = card.querySelector(".provenance-details > summary");
      if (provSummary) {
        provSummary.textContent = PROVENANCE_LABELS.summary_toggle;
      }
      for (const emptyProv of card.querySelectorAll("[data-prov-empty='1']")) {
        emptyProv.textContent = PROVENANCE_LABELS.no_sources;
      }
      for (const kindBadge of card.querySelectorAll(".provenance-meta [data-source-kind]")) {
        kindBadge.textContent = formatProvenanceSourceLabel(kindBadge.dataset.sourceKind);
      }
    }
  }

  async function refresh() {
    if (!state.profileId) {
      items = [];
      preview = null;
      renderPreview();
      renderList();
      return;
    }
    try {
      const [memRes, prevRes] = await Promise.all([
        listMemories(state.profileId, {
          itemType: filterType || undefined,
          status: filterStatus || undefined,
        }),
        getNextSessionPreview(state.profileId),
      ]);
      items = memRes.items || [];
      preview = prevRes;
      renderPreview();
      renderList();
    } catch (err) {
      state.notifyStatus(formatFriendlyError(err?.code, err?.message), true);
    }
  }

  return {
    refresh,
    applyI18n,
  };
}
