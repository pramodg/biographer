/**
 * BYOK Provider & Language Settings UI controller (M7-web).
 */

import { getProfile, getSettings, updateProfile, updateSettings } from "./api.js";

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
  anthropic: "(live audio unsupported for anthropic)",
};

const DEFAULT_LIVE_VOICES = {
  local: "(local audio / OS speech voices)",
  gemini: "Aoede (optional)",
  openai: "marin",
  anthropic: "(n/a)",
};

export function mountSettingsView(container, state) {
  container.replaceChildren();

  const grid = el("div", "grid-2");

  // Left card: BYOK LLM Provider & Secret Settings (INV-3)
  const llmCard = el("form", "card");
  llmCard.id = "byok-settings-form";
  llmCard.appendChild(el("h2", null, "Intelligence & BYOK Settings"));
  llmCard.appendChild(
    el(
      "p",
      "muted-text",
      "Works offline with the zero-key Local Engine, or configure a profile-scoped live LLM key. Keys are masked at rest (INV-3)."
    )
  );

  const formStack = el("div", "settings-form");

  const provGroup = el("div", "field-group");
  const provLbl = el("label", null, "LLM Provider");
  provLbl.htmlFor = "settings-provider";
  const provSel = el("select");
  provSel.id = "settings-provider";
  for (const [val, lbl] of [
    ["local", "Local Biographer Engine (Zero-Key Default)"],
    ["gemini", "Google Gemini (v1beta)"],
    ["openai", "OpenAI"],
    ["anthropic", "Anthropic Claude"],
  ]) {
    const opt = el("option", null, lbl);
    opt.value = val;
    provSel.appendChild(opt);
  }
  provGroup.appendChild(provLbl);
  provGroup.appendChild(provSel);

  const modelGroup = el("div", "field-group");
  const modelLbl = el("label", null, "REST / Book Model Name (optional)");
  modelLbl.htmlFor = "settings-model";
  const modelInput = el("input");
  modelInput.id = "settings-model";
  modelInput.type = "text";
  modelInput.placeholder = "e.g. gemini-2.5-flash";
  modelGroup.appendChild(modelLbl);
  modelGroup.appendChild(modelInput);

  const modeGroup = el("div", "field-group");
  const modeLbl = el("label", null, "Interview Interaction Mode");
  modeLbl.htmlFor = "settings-interaction-mode";
  const modeSel = el("select");
  modeSel.id = "settings-interaction-mode";
  for (const [val, lbl] of [
    ["live_audio", "Live Audio (Default — Full-Duplex Voice + Barge-In)"],
    ["text_fallback", "Text & Clip Fallback"],
  ]) {
    const opt = el("option", null, lbl);
    opt.value = val;
    modeSel.appendChild(opt);
  }
  modeGroup.appendChild(modeLbl);
  modeGroup.appendChild(modeSel);

  const liveModelGroup = el("div", "field-group");
  const liveModelLbl = el("label", null, "Live Audio Model (optional)");
  liveModelLbl.htmlFor = "settings-live-model";
  const liveModelInput = el("input");
  liveModelInput.id = "settings-live-model";
  liveModelInput.type = "text";
  liveModelInput.placeholder = DEFAULT_LIVE_MODELS.local;
  liveModelGroup.appendChild(liveModelLbl);
  liveModelGroup.appendChild(liveModelInput);

  const liveVoiceGroup = el("div", "field-group");
  const liveVoiceLbl = el("label", null, "Live Audio Voice (optional)");
  liveVoiceLbl.htmlFor = "settings-live-voice";
  const liveVoiceInput = el("input");
  liveVoiceInput.id = "settings-live-voice";
  liveVoiceInput.type = "text";
  liveVoiceInput.placeholder = DEFAULT_LIVE_VOICES.local;
  liveVoiceGroup.appendChild(liveVoiceLbl);
  liveVoiceGroup.appendChild(liveVoiceInput);

  const keyStatusRow = el("div", "pill-list");
  const keyBadge = el("span", "badge badge-muted", "Not configured");
  keyBadge.id = "settings-key-status";
  keyStatusRow.appendChild(keyBadge);

  const keyGroup = el("div", "field-group");
  const keyLbl = el("label", null, "API Key (leave blank to preserve existing key)");
  keyLbl.htmlFor = "settings-api-key";
  const keyInput = el("input");
  keyInput.id = "settings-api-key";
  keyInput.type = "password";
  keyInput.autocomplete = "off";
  keyInput.placeholder = "Paste new API key only to set or rotate";
  keyGroup.appendChild(keyLbl);
  keyGroup.appendChild(keyInput);

  const clearRow = el("label", "checkbox-row");
  const clearCheck = el("input");
  clearCheck.id = "settings-clear-key";
  clearCheck.type = "checkbox";
  clearRow.appendChild(clearCheck);
  clearRow.appendChild(el("span", null, "Clear stored API key"));

  const langGroup = el("div", "field-group");
  const langLbl = el("label", null, "Preferred Language Mode");
  langLbl.htmlFor = "settings-lang";
  const langSel = el("select");
  langSel.id = "settings-lang";
  for (const [val, lbl] of [
    ["auto", "Auto / Code-Mixed"],
    ["hinglish", "Hinglish (Roman)"],
    ["hindi", "Hindi (देवनागरी)"],
  ]) {
    const opt = el("option", null, lbl);
    opt.value = val;
    langSel.appendChild(opt);
  }
  langGroup.appendChild(langLbl);
  langGroup.appendChild(langSel);

  const saveSettingsBtn = el("button", "btn-primary", "Save BYOK Settings");
  saveSettingsBtn.id = "settings-save-btn";
  saveSettingsBtn.type = "submit";

  formStack.appendChild(provGroup);
  formStack.appendChild(modelGroup);
  formStack.appendChild(modeGroup);
  formStack.appendChild(liveModelGroup);
  formStack.appendChild(liveVoiceGroup);
  formStack.appendChild(keyStatusRow);
  formStack.appendChild(keyGroup);
  formStack.appendChild(clearRow);
  formStack.appendChild(langGroup);
  formStack.appendChild(saveSettingsBtn);
  llmCard.appendChild(formStack);

  // Right card: Profile Details
  const profileCard = el("form", "card");
  profileCard.id = "profile-edit-form";
  profileCard.appendChild(el("h2", null, "Storyteller Profile"));
  profileCard.appendChild(
    el("p", "muted-text", "Each profile keeps its own isolated sessions, book, memory graph, and BYOK settings.")
  );

  const profStack = el("div", "settings-form");
  const pNameGroup = el("div", "field-group");
  const pNameLbl = el("label", null, "Display Name");
  pNameLbl.htmlFor = "profile-edit-name";
  const pNameInput = el("input");
  pNameInput.id = "profile-edit-name";
  pNameInput.type = "text";
  pNameInput.required = true;
  pNameGroup.appendChild(pNameLbl);
  pNameGroup.appendChild(pNameInput);

  const pBioGroup = el("div", "field-group");
  const pBioLbl = el("label", null, "Bio Note");
  pBioLbl.htmlFor = "profile-edit-bio";
  const pBioInput = el("textarea");
  pBioInput.id = "profile-edit-bio";
  pBioInput.rows = 3;
  pBioGroup.appendChild(pBioLbl);
  pBioGroup.appendChild(pBioInput);

  const saveProfBtn = el("button", "btn-secondary", "Update Profile");
  saveProfBtn.id = "profile-save-btn";
  saveProfBtn.type = "submit";

  profStack.appendChild(pNameGroup);
  profStack.appendChild(pBioGroup);
  profStack.appendChild(saveProfBtn);
  profileCard.appendChild(profStack);

  grid.appendChild(llmCard);
  grid.appendChild(profileCard);
  container.appendChild(grid);

  function syncPlaceholders(provider) {
    modelInput.placeholder = DEFAULT_MODELS[provider] || "(local engine)";
    liveModelInput.placeholder = DEFAULT_LIVE_MODELS[provider] || DEFAULT_LIVE_MODELS.local;
    liveVoiceInput.placeholder = DEFAULT_LIVE_VOICES[provider] || DEFAULT_LIVE_VOICES.local;
  }

  provSel.addEventListener("change", () => {
    syncPlaceholders(provSel.value);
  });

  function renderSettingsData(settings, profile) {
    provSel.value = settings.provider || "local";
    modelInput.value = settings.model || "";
    modeSel.value = settings.interaction_mode || "live_audio";
    liveModelInput.value = settings.live_model || "";
    liveVoiceInput.value = settings.live_voice || "";
    syncPlaceholders(provSel.value);
    langSel.value = settings.preferred_language || "auto";
    keyInput.value = "";
    clearCheck.checked = false;

    if (settings.configured && settings.key_hint) {
      keyBadge.textContent = `Key configured: ${settings.key_hint}`;
      keyBadge.className = "badge badge-sage";
    } else if (settings.configured) {
      keyBadge.textContent = "Key configured";
      keyBadge.className = "badge badge-sage";
    } else {
      keyBadge.textContent = "No API key stored";
      keyBadge.className = "badge badge-muted";
    }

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
        preferred_language: langSel.value,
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
      state.notifyStatus(
        `Settings saved (provider: ${updated.provider}, mode: ${updated.interaction_mode}, hint: ${updated.key_hint || "none"}).`
      );
    } catch (err) {
      state.notifyStatus(`Failed to save settings: ${err.message}`, true);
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
        bio_note: pBioInput.value,
      });
      if (typeof state.reloadProfiles === "function") {
        await state.reloadProfiles(state.profileId);
      }
      state.notifyStatus("Profile details updated.");
    } catch (err) {
      state.notifyStatus(`Profile update failed: ${err.message}`, true);
    } finally {
      saveProfBtn.disabled = false;
    }
  });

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
      state.notifyStatus(`Could not load settings: ${err.message}`, true);
    }
  }

  return { refresh };
}
