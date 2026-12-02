/**
 * Memory Graph & Session Goals inspector UI controller (M7-web).
 */

import {
  createMemory,
  deleteMemory,
  getNextSessionPreview,
  listMemories,
  updateMemory,
} from "./api.js";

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
  addCard.appendChild(el("h3", null, "Add Memory Node / Open Thread"));

  const addGrid = el("div", "inline-form");
  addGrid.style.marginTop = "0.6rem";

  const typeGroup = el("div", "field-group");
  const typeLbl = el("label", null, "Type");
  typeLbl.htmlFor = "memory-add-type";
  const typeSel = el("select");
  typeSel.id = "memory-add-type";
  for (const t of ITEM_TYPES) {
    const opt = el("option", null, t);
    opt.value = t;
    typeSel.appendChild(opt);
  }
  typeGroup.appendChild(typeLbl);
  typeGroup.appendChild(typeSel);

  const labelGroup = el("div", "field-group field-grow");
  const labelLbl = el("label", null, "Label (Hinglish or हिंदी)");
  labelLbl.htmlFor = "memory-add-label";
  const labelInput = el("input");
  labelInput.id = "memory-add-label";
  labelInput.type = "text";
  labelInput.required = true;
  labelInput.maxLength = 240;
  labelInput.placeholder = "e.g. Nani / नानी / Lucknow ki galiyan";
  labelGroup.appendChild(labelLbl);
  labelGroup.appendChild(labelInput);

  const eraGroup = el("div", "field-group");
  const eraLbl = el("label", null, "Life Era");
  eraLbl.htmlFor = "memory-add-era";
  const eraSel = el("select");
  eraSel.id = "memory-add-era";
  for (const er of ERAS) {
    const opt = el("option", null, er || "(none)");
    opt.value = er;
    eraSel.appendChild(opt);
  }
  eraGroup.appendChild(eraLbl);
  eraGroup.appendChild(eraSel);

  const valGroup = el("div", "field-group");
  const valLbl = el("label", null, "Valence");
  valLbl.htmlFor = "memory-add-valence";
  const valInput = el("input");
  valInput.id = "memory-add-valence";
  valInput.type = "text";
  valInput.value = "warm";
  valInput.maxLength = 60;
  valGroup.appendChild(valLbl);
  valGroup.appendChild(valInput);

  const addBtn = el("button", "btn-primary", "Add Memory");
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
  const fTypeLbl = el("label", null, "Filter Type");
  fTypeLbl.htmlFor = "memory-filter-type";
  const fTypeSel = el("select");
  fTypeSel.id = "memory-filter-type";
  fTypeSel.appendChild(el("option", null, "All types"));
  fTypeSel.firstChild.value = "";
  for (const t of ITEM_TYPES) {
    const opt = el("option", null, t);
    opt.value = t;
    fTypeSel.appendChild(opt);
  }
  fTypeGroup.appendChild(fTypeLbl);
  fTypeGroup.appendChild(fTypeSel);

  const fStatusGroup = el("div", "field-group");
  const fStatusLbl = el("label", null, "Filter Status");
  fStatusLbl.htmlFor = "memory-filter-status";
  const fStatusSel = el("select");
  fStatusSel.id = "memory-filter-status";
  fStatusSel.appendChild(el("option", null, "All statuses"));
  fStatusSel.firstChild.value = "";
  for (const st of STATUSES) {
    const opt = el("option", null, st);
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
      previewCard.appendChild(el("h3", null, "Next Session Goal Plan"));
      previewCard.appendChild(el("p", "muted-text", "Select a profile to inspect session goals."));
      return;
    }
    previewCard.appendChild(
      el("h3", null, `Next Session Plan — Session ${preview.session_number}`)
    );
    previewCard.appendChild(el("div", null, `Goal: ${preview.session_goal}`));
    const hookP = el("div", "muted-text", `Opening Hook: ${preview.opening_hook}`);
    hookP.style.marginTop = "0.25rem";
    previewCard.appendChild(hookP);

    const stats = el("div", "pill-list");
    stats.style.marginTop = "0.45rem";
    stats.appendChild(
      el(
        "span",
        "badge badge-muted",
        `Skipped deferred threads: ${preview.skipped_deferred_count}`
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
        el("p", "muted-text", "No memory items yet. Interview turns automatically populate your memory graph.")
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
      metaPills.appendChild(el("span", "badge", item.item_type));
      metaPills.appendChild(
        el(
          "span",
          item.status === "deferred" || item.status === "archived"
            ? "badge badge-muted"
            : "badge badge-sage",
          item.status
        )
      );
      metaPills.appendChild(
        el("span", "badge badge-muted", `mentions: ${item.mention_count}`)
      );
      metaPills.appendChild(
        el("span", "badge badge-muted", `key: ${item.canonical_key}`)
      );
      if (item.era) {
        metaPills.appendChild(el("span", "badge", item.era));
      }
      if (item.emotional_valence) {
        metaPills.appendChild(el("span", "badge badge-muted", item.emotional_valence));
      }
      titleGroup.appendChild(metaPills);

      const actions = el("div", "form-actions");

      const editBtn = el("button", "btn-ghost btn-sm", "Edit");
      editBtn.type = "button";
      const resolveBtn = el("button", "btn-secondary btn-sm", "Resolve");
      resolveBtn.type = "button";
      const deferBtn = el("button", "btn-ghost btn-sm", "Defer");
      deferBtn.type = "button";
      const activateBtn = el("button", "btn-ghost btn-sm", "Activate");
      activateBtn.type = "button";
      const delBtn = el("button", "btn-danger btn-sm", "Delete");
      delBtn.type = "button";

      resolveBtn.addEventListener("click", async () => {
        await changeStatus(item.id, "resolved");
      });
      deferBtn.addEventListener("click", async () => {
        await changeStatus(item.id, "deferred");
      });
      activateBtn.addEventListener("click", async () => {
        await changeStatus(item.id, "active");
      });
      delBtn.addEventListener("click", async () => {
        if (!state.profileId) {
          return;
        }
        try {
          await deleteMemory(state.profileId, item.id);
          await refresh();
          state.notifyStatus(`Deleted memory "${item.label}".`);
        } catch (err) {
          state.notifyStatus(`Delete failed: ${err.message}`, true);
        }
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

      if (item.aliases && item.aliases.length > 0) {
        const aliasLine = el(
          "div",
          "muted-text",
          `Cross-script aliases: ${item.aliases.join(", ")}`
        );
        aliasLine.style.marginTop = "0.35rem";
        card.appendChild(aliasLine);
      }

      // Inline edit form (hidden until Edit clicked)
      const editForm = el("form", "inline-form hidden");
      editForm.style.marginTop = "0.65rem";
      const eLabel = el("input");
      eLabel.type = "text";
      eLabel.value = item.label;
      eLabel.required = true;
      const eValence = el("input");
      eValence.type = "text";
      eValence.value = item.emotional_valence || "neutral";
      const eSave = el("button", "btn-primary btn-sm", "Save");
      eSave.type = "submit";
      const eCancel = el("button", "btn-ghost btn-sm", "Cancel");
      eCancel.type = "button";

      editBtn.addEventListener("click", () => {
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
          state.notifyStatus("Memory item updated.");
        } catch (err) {
          state.notifyStatus(`Update failed: ${err.message}`, true);
        }
      });

      editForm.appendChild(eLabel);
      editForm.appendChild(eValence);
      editForm.appendChild(eSave);
      editForm.appendChild(eCancel);
      card.appendChild(editForm);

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
      state.notifyStatus(`Memory status set to ${status}.`);
    } catch (err) {
      state.notifyStatus(`Could not update memory: ${err.message}`, true);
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
      state.notifyStatus(`Added memory "${label}".`);
    } catch (err) {
      state.notifyStatus(`Failed to add memory: ${err.message}`, true);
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
      state.notifyStatus(`Could not load memory graph: ${err.message}`, true);
    }
  }

  return { refresh };
}
