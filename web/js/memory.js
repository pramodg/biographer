/**
 * Memory Graph & Session Goals inspector UI controller (M7-web).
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
  formatFriendlyError,
  formatMemoryTypeLabel,
  formatMemoryValenceLabel,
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

const STATUS_LABELS = Object.freeze({
  active: "सक्रिय · Active",
  explored: "बात हो चुकी · Explored",
  resolved: "पूरा हुआ · Resolved",
  deferred: "टाला गया · Deferred",
  archived: "संग्रहित · Archived",
});

const ERA_LABELS = Object.freeze({
  "": "कोई नहीं · (none)",
  bachpan: "बचपन · Bachpan",
  youth: "जवानी · Youth",
  career: "कामकाज · Career",
  family: "परिवार · Family",
  milestones: "ख़ास पड़ाव · Milestones",
  reflections: "सोच और सीख · Reflections",
});

function formatStatusLabel(status) {
  const key = String(status || "").trim();
  return STATUS_LABELS[key] || key;
}

function formatEraLabel(era) {
  const key = String(era || "").trim();
  return ERA_LABELS[key] || key;
}

function renderMemoryProvenanceSources(drawerEl, sources) {
  drawerEl.replaceChildren();
  const list = Array.isArray(sources) ? sources : [];
  if (list.length === 0) {
    drawerEl.appendChild(el("p", "muted-text", PROVENANCE_LABELS.no_sources));
    return;
  }
  for (const rec of list) {
    const itemEl = el("div", "provenance-source-item");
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
    itemEl.appendChild(meta);

    if (rec.source_quote && String(rec.source_quote).trim()) {
      itemEl.appendChild(el("blockquote", "provenance-quote", String(rec.source_quote).trim()));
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

  container.replaceChildren();

  // Next Session Goal Preview Card
  const previewCard = el("section", "goal-banner");
  previewCard.id = "memory-next-session-preview";
  container.appendChild(previewCard);

  // Add Memory Item Form
  const addCard = el("form", "card");
  addCard.id = "memory-add-form";
  addCard.style.marginBottom = "1rem";
  addCard.appendChild(el("h3", null, "नई याद या विषय जोड़ें · Add Memory Node / Open Thread"));

  const addGrid = el("div", "inline-form");
  addGrid.style.marginTop = "0.6rem";

  const typeGroup = el("div", "field-group");
  const typeLbl = el("label", null, "प्रकार · Type");
  typeLbl.htmlFor = "memory-add-type";
  const typeSel = el("select");
  typeSel.id = "memory-add-type";
  for (const t of ITEM_TYPES) {
    const opt = el("option", null, formatMemoryTypeLabel(t));
    opt.value = t;
    typeSel.appendChild(opt);
  }
  typeGroup.appendChild(typeLbl);
  typeGroup.appendChild(typeSel);

  const labelGroup = el("div", "field-group field-grow");
  const labelLbl = el("label", null, "याद का नाम (हिंदी या हिंग्लिश) · Label");
  labelLbl.htmlFor = "memory-add-label";
  const labelInput = el("input");
  labelInput.id = "memory-add-label";
  labelInput.type = "text";
  labelInput.required = true;
  labelInput.maxLength = 240;
  labelInput.placeholder = "जैसे: नानी / Nani / लखनऊ की गलियाँ";
  labelGroup.appendChild(labelLbl);
  labelGroup.appendChild(labelInput);

  const eraGroup = el("div", "field-group");
  const eraLbl = el("label", null, "जीवन का दौर · Life Era");
  eraLbl.htmlFor = "memory-add-era";
  const eraSel = el("select");
  eraSel.id = "memory-add-era";
  for (const er of ERAS) {
    const opt = el("option", null, formatEraLabel(er));
    opt.value = er;
    eraSel.appendChild(opt);
  }
  eraGroup.appendChild(eraLbl);
  eraGroup.appendChild(eraSel);

  const valGroup = el("div", "field-group");
  const valLbl = el("label", null, "भावना · Emotional Tone");
  valLbl.htmlFor = "memory-add-valence";
  const valInput = el("input");
  valInput.id = "memory-add-valence";
  valInput.type = "text";
  valInput.value = "warm";
  valInput.maxLength = 60;
  valGroup.appendChild(valLbl);
  valGroup.appendChild(valInput);

  const addBtn = el("button", "btn-primary", "याद जोड़ें · Add Memory");
  addBtn.id = "memory-add-btn";
  addBtn.type = "submit";

  addGrid.appendChild(typeGroup);
  addGrid.appendChild(labelGroup);
  addGrid.appendChild(eraGroup);
  addGrid.appendChild(valGroup);
  addGrid.appendChild(addBtn);
  addCard.appendChild(addGrid);
  container.appendChild(addCard);

  // Filter Bar
  const filterRow = el("div", "inline-form");
  filterRow.style.marginBottom = "1rem";
  const fTypeGroup = el("div", "field-group");
  const fTypeLbl = el("label", null, "प्रकार से छांटें · Filter Type");
  fTypeLbl.htmlFor = "memory-filter-type";
  const fTypeSel = el("select");
  fTypeSel.id = "memory-filter-type";
  const allTypesOpt = el("option", null, "सभी प्रकार · All types");
  allTypesOpt.value = "";
  fTypeSel.appendChild(allTypesOpt);
  for (const t of ITEM_TYPES) {
    const opt = el("option", null, formatMemoryTypeLabel(t));
    opt.value = t;
    fTypeSel.appendChild(opt);
  }
  fTypeGroup.appendChild(fTypeLbl);
  fTypeGroup.appendChild(fTypeSel);

  const fStatusGroup = el("div", "field-group");
  const fStatusLbl = el("label", null, "स्थिति से छांटें · Filter Status");
  fStatusLbl.htmlFor = "memory-filter-status";
  const fStatusSel = el("select");
  fStatusSel.id = "memory-filter-status";
  const allStatusesOpt = el("option", null, "सभी स्थितियाँ · All statuses");
  allStatusesOpt.value = "";
  fStatusSel.appendChild(allStatusesOpt);
  for (const st of STATUSES) {
    const opt = el("option", null, formatStatusLabel(st));
    opt.value = st;
    fStatusSel.appendChild(opt);
  }
  fStatusGroup.appendChild(fStatusLbl);
  fStatusGroup.appendChild(fStatusSel);

  filterRow.appendChild(fTypeGroup);
  filterRow.appendChild(fStatusGroup);
  container.appendChild(filterRow);

  // Memory Items Container
  const listEl = el("div", "list-stack");
  listEl.id = "memory-items-list";
  container.appendChild(listEl);

  function renderPreview() {
    previewCard.replaceChildren();
    if (!preview) {
      previewCard.appendChild(el("h3", null, "अगली बातचीत की योजना · Next Session Plan"));
      previewCard.appendChild(
        el("p", "muted-text", "योजना देखने के लिए ऊपर प्रोफ़ाइल चुनें। Select a profile to inspect session goals.")
      );
      return;
    }
    previewCard.appendChild(
      el(
        "h3",
        null,
        `अगली बातचीत की योजना · Next Session Plan — सत्र ${preview.session_number}`
      )
    );
    previewCard.appendChild(el("div", null, `लक्ष्य · Goal: ${preview.session_goal}`));
    const hookP = el("div", "muted-text", `शुरुआती सवाल · Opening Hook: ${preview.opening_hook}`);
    hookP.style.marginTop = "0.25rem";
    previewCard.appendChild(hookP);

    const stats = el("div", "pill-list");
    stats.style.marginTop = "0.45rem";
    stats.appendChild(
      el(
        "span",
        "badge badge-muted",
        `टाले गए विषय · Skipped deferred threads: ${preview.skipped_deferred_count}`
      )
    );
    for (const sug of preview.adaptive_suggestions || []) {
      stats.appendChild(el("span", "badge", sug));
    }
    previewCard.appendChild(stats);
  }

  function renderList() {
    listEl.replaceChildren();
    if (!items || items.length === 0) {
      listEl.appendChild(
        el(
          "p",
          "muted-text",
          "अभी कोई याद सूची में नहीं है — बातचीत के दौरान ये अपने आप जुड़ जाएँगी। No memory items yet."
        )
      );
      return;
    }
    for (const item of items) {
      const card = el("article", "card-white");
      card.dataset.memoryId = item.id;

      const hdr = el("div", "section-header");
      const titleGroup = el("div");
      titleGroup.appendChild(el("strong", null, item.label));
      const metaPills = el("div", "pill-list");
      metaPills.style.marginTop = "0.25rem";

      const typeBadge = el("span", "badge");
      typeBadge.appendChild(document.createTextNode(formatMemoryTypeLabel(item.item_type)));
      typeBadge.appendChild(el("span", "sr-only", ` ${item.item_type}`));
      metaPills.appendChild(typeBadge);

      const statusBadge = el(
        "span",
        item.status === "deferred" || item.status === "archived"
          ? "badge badge-muted"
          : "badge badge-sage"
      );
      statusBadge.appendChild(document.createTextNode(formatStatusLabel(item.status)));
      statusBadge.appendChild(el("span", "sr-only", ` ${item.status}`));
      metaPills.appendChild(statusBadge);

      const mentionBadge = el("span", "badge badge-muted");
      mentionBadge.appendChild(document.createTextNode(`चर्चा · ${item.mention_count} बार`));
      mentionBadge.appendChild(el("span", "sr-only", ` mentions: ${item.mention_count}`));
      metaPills.appendChild(mentionBadge);

      metaPills.appendChild(el("span", "sr-only", `key: ${item.canonical_key}`));

      if (item.era) {
        metaPills.appendChild(el("span", "badge", formatEraLabel(item.era)));
      }
      if (item.emotional_valence) {
        const valBadge = el("span", "badge badge-muted");
        valBadge.appendChild(
          document.createTextNode(formatMemoryValenceLabel(item.emotional_valence))
        );
        valBadge.appendChild(el("span", "sr-only", ` ${item.emotional_valence}`));
        metaPills.appendChild(valBadge);
      }
      titleGroup.appendChild(metaPills);

      const actions = el("div", "form-actions");

      const editBtn = el("button", "btn-ghost btn-sm", "बदलें · Edit");
      editBtn.type = "button";
      const resolveBtn = el("button", "btn-secondary btn-sm", "पूरा हुआ · Resolve");
      resolveBtn.type = "button";
      const deferBtn = el("button", "btn-ghost btn-sm", "अभी नहीं · Defer");
      deferBtn.type = "button";
      const activateBtn = el("button", "btn-ghost btn-sm", "चालू करें · Activate");
      activateBtn.type = "button";
      const delBtn = el("button", "btn-danger btn-sm", "हटाएं · Delete");
      delBtn.type = "button";
      delBtn.setAttribute("aria-expanded", "false");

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

      // Inline 2-step Safe Delete confirmation bar (REQ-10, AC-4(g))
      const safeDeleteBar = el("div", "safe-delete-confirm hidden");
      safeDeleteBar.setAttribute("role", "alertdialog");
      safeDeleteBar.setAttribute("aria-label", `हटाने की पुष्टि · Confirm delete ${item.label}`);
      const confirmPrompt = el(
        "span",
        "muted-text",
        `क्या आप "${item.label}" को हटाना चाहते हैं? · Confirm removing "${item.label}"?`
      );
      const confirmActions = el("div", "form-actions");
      const confirmDelBtn = el("button", "btn-danger btn-sm", "हटाएं · Confirm Delete");
      confirmDelBtn.type = "button";
      const cancelDelBtn = el("button", "btn-ghost btn-sm", "रद्द करें · Cancel");
      cancelDelBtn.type = "button";
      confirmActions.appendChild(confirmDelBtn);
      confirmActions.appendChild(cancelDelBtn);
      safeDeleteBar.appendChild(confirmPrompt);
      safeDeleteBar.appendChild(confirmActions);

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
          state.notifyStatus(`याद हटाई गई · Deleted memory "${item.label}".`);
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
          "muted-text",
          `अन्य नाम · Related names: ${item.aliases.join(", ")}`
        );
        aliasLine.style.marginTop = "0.35rem";
        card.appendChild(aliasLine);
      }

      // Inline edit form (hidden until Edit clicked) with explicit accessible <label>s
      const safeDomId = String(item.id).replace(/[^a-zA-Z0-9_-]/g, "");
      const editForm = el("form", "inline-form hidden");
      editForm.style.marginTop = "0.65rem";

      const editLabelGroup = el("div", "field-group field-grow");
      const editLabelLbl = el("label", null, "याद का नाम · Label");
      const editLabelId = `memory-edit-label-${safeDomId}`;
      editLabelLbl.htmlFor = editLabelId;
      const eLabel = el("input");
      eLabel.id = editLabelId;
      eLabel.type = "text";
      eLabel.value = item.label;
      eLabel.required = true;
      editLabelGroup.appendChild(editLabelLbl);
      editLabelGroup.appendChild(eLabel);

      const editValGroup = el("div", "field-group");
      const editValLbl = el("label", null, "भावना · Emotional Tone");
      const editValId = `memory-edit-valence-${safeDomId}`;
      editValLbl.htmlFor = editValId;
      const eValence = el("input");
      eValence.id = editValId;
      eValence.type = "text";
      eValence.value = item.emotional_valence || "neutral";
      editValGroup.appendChild(editValLbl);
      editValGroup.appendChild(eValence);

      const editActions = el("div", "form-actions");
      const eSave = el("button", "btn-primary btn-sm", "सहेजें · Save");
      eSave.type = "submit";
      const eCancel = el("button", "btn-ghost btn-sm", "रद्द करें · Cancel");
      eCancel.type = "button";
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
          state.notifyStatus("याद अद्यतन हो गई · Memory item updated.");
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
        provDrawer.replaceChildren(el("p", "muted-text", "Loading..."));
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
      state.notifyStatus(`स्थिति बदली गई · Memory status set to ${formatStatusLabel(status)}.`);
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
      await refresh();
      state.notifyStatus(`याद जोड़ी गई · Added memory "${label}".`);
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

  return { refresh };
}

