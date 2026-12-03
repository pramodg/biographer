/**
 * BYOK Provider & Language Settings UI controller (M7-book-memory-settings).
 */

import { getProfile, getSettings, updateProfile, updateSettings } from "./api.js";
import {
  formatFriendlyError,
  normalizeConversationLang,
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

const DEFAULT_MODELS = {
  local: "",
  gemini: "gemini-2.5-flash",
  openai: "gpt-4o-mini",
  anthropic: "claude-3-5-sonnet-latest",
};

const DEFAULT_LIVE_MODELS = {
  local: "biographer-local-live-v1",
  gemini: "gemini-2.5-flash-native-audio-preview-12-2025",
  openai: "gpt-realtime",
  anthropic: "—",
};

const DEFAULT_LIVE_VOICES = {
  local: "en-IN / hi-IN",
  gemini: "Aoede",
  openai: "marin",
  anthropic: "—",
};

export function mountSettingsView(container, state) {
  let lastSettings = null;

  function notifyKey(key, vars = null, isError = false) {
    if (typeof state.notifyStatusKey === "function") {
      state.notifyStatusKey(key, vars, isError);
    } else {
      state.notifyStatus(t(key, vars), isError);
    }
  }

  container.replaceChildren();

  // Group 1: Audio Language, Interaction Mode & BYOK Provider Settings
  const llmCard = el("form", "settings-group");
  llmCard.id = "byok-settings-form";

  const llmHeading = el("h2");
  setI18n(llmHeading, "settings.title");
  llmHeading.style.marginTop = "0";
  llmCard.appendChild(llmHeading);

  const llmSub = el("p", "muted-text");
  setI18n(llmSub, "settings.subtitle");
  llmCard.appendChild(llmSub);

  const formStack = el("div", "settings-form");

  // Row 1: Interaction Mode (strictly outside #settings-cloud-details)
  const modeRow = el("div", "settings-group-row");
  const modeGroup = el("div", "field-group");
  const modeLbl = el("label");
  modeLbl.htmlFor = "settings-interaction-mode";
  setI18n(modeLbl, "settings.interactionModeLabel");
  const modeSel = el("select");
  modeSel.id = "settings-interaction-mode";
  for (const [val, i18nKey] of [
    ["live_audio", "settings.modeLiveAudio"],
    ["text_fallback", "settings.modeTextFallback"],
  ]) {
    const opt = el("option");
    opt.value = val;
    setI18n(opt, i18nKey);
    modeSel.appendChild(opt);
  }
  modeGroup.appendChild(modeLbl);
  modeGroup.appendChild(modeSel);
  modeRow.appendChild(modeGroup);

  // Row 2: Conversation Audio Language (hinglish | hindi | english)
  const langRow = el("div", "settings-group-row");
  const langGroup = el("div", "field-group");
  const langLbl = el("label");
  langLbl.htmlFor = "settings-lang";
  setI18n(langLbl, "settings.conversationLangLabel");
  const langSel = el("select");
  langSel.id = "settings-lang";
  for (const [val, i18nKey] of [
    ["hinglish", "lang.hinglish"],
    ["hindi", "lang.hindi"],
    ["english", "lang.english"],
  ]) {
    const opt = el("option");
    opt.value = val;
    setI18n(opt, i18nKey);
    langSel.appendChild(opt);
  }
  langGroup.appendChild(langLbl);
  langGroup.appendChild(langSel);
  langRow.appendChild(langGroup);

  // Row 3: AI Provider + Key Status Badge
  const provRow = el("div", "settings-group-row");
  const provGroup = el("div", "field-group");
  const provLbl = el("label");
  provLbl.htmlFor = "settings-provider";
  setI18n(provLbl, "settings.providerLabel");
  const provSel = el("select");
  provSel.id = "settings-provider";
  for (const [val, i18nKey] of [
    ["local", "settings.providerLocal"],
    ["gemini", "settings.providerGemini"],
    ["openai", "settings.providerOpenai"],
    ["anthropic", "settings.providerAnthropic"],
  ]) {
    const opt = el("option");
    opt.value = val;
    setI18n(opt, i18nKey);
    provSel.appendChild(opt);
  }
  provGroup.appendChild(provLbl);
  provGroup.appendChild(provSel);

  const keyStatusRow = el("div", "pill-list");
  keyStatusRow.style.marginTop = "0.65rem";
  const keyBadge = el("span", "badge badge-muted");
  keyBadge.id = "settings-key-status";
  setI18n(keyBadge, "settings.keyNone");
  keyStatusRow.appendChild(keyBadge);

  provRow.appendChild(provGroup);
  provRow.appendChild(keyStatusRow);

  // Row 4: Progressive disclosure drawer for cloud provider fields
  const cloudRow = el("div", "settings-group-row");
  const cloudDetails = document.createElement("details");
  cloudDetails.id = "settings-cloud-details";
  cloudDetails.className = "settings-cloud-details";
  const cloudSummary = el("summary", "settings-cloud-summary");
  setI18n(cloudSummary, "settings.cloudSummary");
  cloudDetails.appendChild(cloudSummary);

  const cloudBody = el("div", "settings-cloud-body");

  const modelGroup = el("div", "field-group");
  const modelLbl = el("label");
  modelLbl.htmlFor = "settings-model";
  setI18n(modelLbl, "settings.modelLabel");
  const modelInput = el("input");
  modelInput.id = "settings-model";
  modelInput.type = "text";
  modelInput.placeholder = "gemini-2.5-flash";
  modelGroup.appendChild(modelLbl);
  modelGroup.appendChild(modelInput);

  const liveModelGroup = el("div", "field-group");
  const liveModelLbl = el("label");
  liveModelLbl.htmlFor = "settings-live-model";
  setI18n(liveModelLbl, "settings.liveModelLabel");
  const liveModelInput = el("input");
  liveModelInput.id = "settings-live-model";
  liveModelInput.type = "text";
  liveModelInput.placeholder = DEFAULT_LIVE_MODELS.local;
  liveModelGroup.appendChild(liveModelLbl);
  liveModelGroup.appendChild(liveModelInput);

  const liveVoiceGroup = el("div", "field-group");
  const liveVoiceLbl = el("label");
  liveVoiceLbl.htmlFor = "settings-live-voice";
  setI18n(liveVoiceLbl, "settings.liveVoiceLabel");
  const liveVoiceInput = el("input");
  liveVoiceInput.id = "settings-live-voice";
  liveVoiceInput.type = "text";
  liveVoiceInput.placeholder = DEFAULT_LIVE_VOICES.local;
  liveVoiceGroup.appendChild(liveVoiceLbl);
  liveVoiceGroup.appendChild(liveVoiceInput);

  const keyGroup = el("div", "field-group");
  const keyLbl = el("label");
  keyLbl.htmlFor = "settings-api-key";
  setI18n(keyLbl, "settings.apiKeyLabel");
  const keyInput = el("input");
  keyInput.id = "settings-api-key";
  keyInput.type = "password";
  keyInput.autocomplete = "off";
  setI18nPlaceholder(keyInput, "settings.apiKeyPlaceholder");
  keyGroup.appendChild(keyLbl);
  keyGroup.appendChild(keyInput);

  const clearRow = el("label", "checkbox-row");
  const clearCheck = el("input");
  clearCheck.id = "settings-clear-key";
  clearCheck.type = "checkbox";
  const clearText = el("span");
  setI18n(clearText, "settings.clearKeyLabel");
  clearRow.appendChild(clearCheck);
  clearRow.appendChild(clearText);

  cloudBody.appendChild(modelGroup);
  cloudBody.appendChild(liveModelGroup);
  cloudBody.appendChild(liveVoiceGroup);
  cloudBody.appendChild(keyGroup);
  cloudBody.appendChild(clearRow);
  cloudDetails.appendChild(cloudBody);
  cloudRow.appendChild(cloudDetails);

  // Row 5: Save Settings Action
  const saveRow = el("div", "settings-group-row");
  const saveSettingsBtn = el("button", "btn-primary");
  saveSettingsBtn.id = "settings-save-btn";
  saveSettingsBtn.type = "submit";
  setI18n(saveSettingsBtn, "settings.saveBtn");
  saveRow.appendChild(saveSettingsBtn);

  formStack.appendChild(modeRow);
  formStack.appendChild(langRow);
  formStack.appendChild(provRow);
  formStack.appendChild(cloudRow);
  formStack.appendChild(saveRow);
  llmCard.appendChild(formStack);

  // Group 2: Storyteller Profile Details
  const profileCard = el("form", "settings-group");
  profileCard.id = "profile-edit-form";

  const profHeading = el("h2");
  setI18n(profHeading, "settings.profileTitle");
  profHeading.style.marginTop = "0";
  profileCard.appendChild(profHeading);

  const profSub = el("p", "muted-text");
  setI18n(profSub, "settings.profileSubtitle");
  profileCard.appendChild(profSub);

  const profStack = el("div", "settings-form");

  const pNameRow = el("div", "settings-group-row");
  const pNameGroup = el("div", "field-group");
  const pNameLbl = el("label");
  pNameLbl.htmlFor = "profile-edit-name";
  setI18n(pNameLbl, "settings.displayNameLabel");
  const pNameInput = el("input");
  pNameInput.id = "profile-edit-name";
  pNameInput.type = "text";
  pNameInput.required = true;
  pNameInput.setAttribute("data-user-content", "true");
  pNameGroup.appendChild(pNameLbl);
  pNameGroup.appendChild(pNameInput);
  pNameRow.appendChild(pNameGroup);

  const pBioRow = el("div", "settings-group-row");
  const pBioGroup = el("div", "field-group");
  const pBioLbl = el("label");
  pBioLbl.htmlFor = "profile-edit-bio";
  setI18n(pBioLbl, "settings.bioLabel");
  const pBioInput = el("textarea");
  pBioInput.id = "profile-edit-bio";
  pBioInput.rows = 3;
  pBioInput.setAttribute("data-user-content", "true");
  pBioGroup.appendChild(pBioLbl);
  pBioGroup.appendChild(pBioInput);
  pBioRow.appendChild(pBioGroup);

  const pSaveRow = el("div", "settings-group-row");
  const saveProfBtn = el("button", "btn-secondary");
  saveProfBtn.id = "profile-save-btn";
  saveProfBtn.type = "submit";
  setI18n(saveProfBtn, "settings.updateProfileBtn");
  pSaveRow.appendChild(saveProfBtn);

  profStack.appendChild(pNameRow);
  profStack.appendChild(pBioRow);
  profStack.appendChild(pSaveRow);
  profileCard.appendChild(profStack);

  container.appendChild(llmCard);
  container.appendChild(profileCard);

  function syncPlaceholders(provider) {
    modelInput.placeholder = DEFAULT_MODELS[provider] || "local";
    liveModelInput.placeholder = DEFAULT_LIVE_MODELS[provider] || DEFAULT_LIVE_MODELS.local;
    liveVoiceInput.placeholder = DEFAULT_LIVE_VOICES[provider] || DEFAULT_LIVE_VOICES.local;
  }

  function renderKeyBadge(settings) {
    if (!settings) {
      setI18n(keyBadge, "settings.keyNone");
      keyBadge.className = "badge badge-muted";
      return;
    }
    if (settings.configured && settings.key_hint) {
      setI18n(keyBadge, "settings.keySaved", { hint: settings.key_hint });
      keyBadge.className = "badge badge-sage";
    } else if (settings.configured) {
      setI18n(keyBadge, "settings.keyEnv");
      keyBadge.className = "badge badge-sage";
    } else if (settings.key_hint) {
      setI18n(keyBadge, "settings.keyLocalInactive", { hint: settings.key_hint });
      keyBadge.className = "badge badge-muted";
    } else {
      setI18n(keyBadge, "settings.keyNone");
      keyBadge.className = "badge badge-muted";
    }
  }

  provSel.addEventListener("change", () => {
    syncPlaceholders(provSel.value);
    cloudDetails.open = provSel.value !== "local";
  });

  function renderSettingsData(settings, profile) {
    lastSettings = settings || null;
    provSel.value = settings.provider || "local";
    cloudDetails.open = provSel.value !== "local";
    modelInput.value = settings.model || "";
    modeSel.value = settings.interaction_mode || "live_audio";
    liveModelInput.value = settings.live_model || "";
    liveVoiceInput.value = settings.live_voice || "";
    syncPlaceholders(provSel.value);
    langSel.value = normalizeConversationLang(settings.preferred_language);
    keyInput.value = "";
    clearCheck.checked = false;

    renderKeyBadge(settings);

    if (profile) {
      pNameInput.value = profile.display_name || "";
      pBioInput.value = profile.bio_note || "";
    }
  }

  llmCard.addEventListener("submit", async (evt) => {
    evt.preventDefault();
    if (!state.profileId) {
      return;
    }
    saveSettingsBtn.disabled = true;
    try {
      const payload = {
        provider: provSel.value,
        model: modelInput.value.trim() || null,
        clear_api_key: clearCheck.checked,
        preferred_language: normalizeConversationLang(langSel.value),
        interaction_mode: modeSel.value,
        live_model: liveModelInput.value.trim() || null,
        live_voice: liveVoiceInput.value.trim() || null,
      };
      const typedKey = keyInput.value.trim();
      if (typedKey && !clearCheck.checked) {
        payload.api_key = typedKey;
      }
      const updated = await updateSettings(state.profileId, payload);
      const prof = await getProfile(state.profileId);
      renderSettingsData(updated, prof);
      if (typeof state.onDataChanged === "function") {
        state.onDataChanged("settings");
      }
      notifyKey("settings.statusSaved", {
        provider: updated.provider,
        mode: updated.interaction_mode,
        hint: updated.key_hint || "none",
      });
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("settings.errSave")),
        true
      );
    } finally {
      saveSettingsBtn.disabled = false;
    }
  });

  profileCard.addEventListener("submit", async (evt) => {
    evt.preventDefault();
    if (!state.profileId) {
      return;
    }
    const name = pNameInput.value.trim();
    if (!name) {
      return;
    }
    saveProfBtn.disabled = true;
    try {
      await updateProfile(state.profileId, {
        display_name: name,
        bio_note: pBioInput.value.trim(),
      });
      if (typeof state.reloadProfiles === "function") {
        await state.reloadProfiles(state.profileId);
      }
      notifyKey("settings.statusProfileUpdated");
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("settings.errProfileUpdate")),
        true
      );
    } finally {
      saveProfBtn.disabled = false;
    }
  });

  /**
   * Non-destructive in-place i18n patching (INV-6):
   * Preserves unsaved #settings-api-key, #settings-model, #settings-live-model,
   * #settings-live-voice, #profile-edit-name, #profile-edit-bio, and #settings-cloud-details.open.
   */
  function applyI18n() {
    renderKeyBadge(lastSettings);
  }

  async function refresh() {
    if (!state.profileId) {
      return;
    }
    try {
      const [settings, profile] = await Promise.all([
        getSettings(state.profileId),
        getProfile(state.profileId),
      ]);
      renderSettingsData(settings, profile);
    } catch (err) {
      state.notifyStatus(
        formatFriendlyError(err?.code, err?.message || t("settings.errLoad")),
        true
      );
    }
  }

  return {
    refresh,
    applyI18n,
  };
}
