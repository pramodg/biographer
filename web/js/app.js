/**
 * Top-level SPA router and state coordinator (M5-shell-styles).
 */

import { createProfile, fetchHealth, listProfiles } from "./api.js";
import { mountBookView } from "./book.js";
import { mountInterviewView } from "./interview.js";
import { mountMemoryView } from "./memory.js";
import { mountSettingsView } from "./settings.js";
import {
  applyStaticI18n,
  formatFriendlyError,
  formatLanguageName,
  getUiLang,
  initTextScaleControls,
  setUiLang,
  syncDocumentLang,
  t,
} from "./ui_labels.js";

const STORAGE_KEY = "biographer.activeProfileId";

export function createAppState() {
  return {
    activeTab: "interview",
    profileId: null,
    profiles: [],
    notifyStatus: () => {},
    notifyStatusKey: () => {},
    setActiveTab: () => {},
    reloadProfiles: async () => {},
    openFocusedInterview: async () => {},
    onDataChanged: () => {},
    teardownActiveMedia: () => {},
  };
}

async function bootstrapApp() {
  initTextScaleControls();
  setUiLang(getUiLang());

  const state = createAppState();
  const banner = document.getElementById("status-banner");
  const uiLangSelect = document.getElementById("ui-language-select");
  const profileSelect = document.getElementById("profile-select");
  const newProfileBtn = document.getElementById("new-profile-btn");
  const newProfilePanel = document.getElementById("new-profile-panel");
  const newProfileForm = document.getElementById("new-profile-form");
  const newProfileName = document.getElementById("new-profile-name");
  const newProfileLang = document.getElementById("new-profile-lang");
  const newProfileBio = document.getElementById("new-profile-bio");
  const cancelNewProfileBtn = document.getElementById("cancel-new-profile-btn");

  if (uiLangSelect) {
    uiLangSelect.value = getUiLang();
  }

  let lastStatusMeta = null;

  state.notifyStatus = (message, isError = false, i18nMeta = null) => {
    if (!banner) {
      return;
    }
    lastStatusMeta = i18nMeta ? { ...i18nMeta, isError: Boolean(isError) } : null;
    banner.textContent = String(message || "");
    banner.classList.toggle("is-error", Boolean(isError));
  };

  state.notifyStatusKey = (key, vars = null, isError = false) => {
    state.notifyStatus(t(key, vars), isError, { type: "key", key, vars });
  };

  function notifyStatusError(err, fallbackKey) {
    const code = err && typeof err.code === "string" ? err.code : null;
    const fallbackMessage = err && typeof err.message === "string" ? err.message : "";
    const msg = formatFriendlyError(code, fallbackMessage || t(fallbackKey));
    state.notifyStatus(msg, true, {
      type: "error",
      code,
      fallbackKey,
      fallbackMessage,
    });
  }

  function reapplyBannerI18n() {
    if (!banner || !lastStatusMeta) {
      return;
    }
    if (lastStatusMeta.type === "key") {
      banner.textContent = t(lastStatusMeta.key, lastStatusMeta.vars);
    } else if (lastStatusMeta.type === "error") {
      banner.textContent = formatFriendlyError(
        lastStatusMeta.code,
        lastStatusMeta.fallbackMessage || t(lastStatusMeta.fallbackKey)
      );
    }
  }

  function setActiveTab(target) {
    state.activeTab = target;
    const buttons = document.querySelectorAll(".tab-btn");
    const panels = document.querySelectorAll(".tab-panel");
    for (const b of buttons) {
      const isMatch = b.dataset.tab === target;
      b.classList.toggle("active", isMatch);
      if (isMatch) {
        b.setAttribute("aria-current", "page");
      } else {
        b.removeAttribute("aria-current");
      }
    }
    for (const p of panels) {
      p.classList.toggle("active", p.id === `view-${target}`);
    }
  }
  state.setActiveTab = setActiveTab;

  const interviewCtrl = mountInterviewView(document.getElementById("view-interview"), state);
  const bookCtrl = mountBookView(document.getElementById("view-book"), state);
  const memoryCtrl = mountMemoryView(document.getElementById("view-memory"), state);
  const settingsCtrl = mountSettingsView(document.getElementById("view-settings"), state);
  setUiLang(getUiLang());

  state.teardownActiveMedia = () => {
    if (typeof interviewCtrl.teardownLive === "function") {
      interviewCtrl.teardownLive();
    }
    if (typeof bookCtrl.teardownMedia === "function") {
      bookCtrl.teardownMedia();
    }
  };

  function resetAllForProfileSwitch() {
    state.teardownActiveMedia();
    if (typeof interviewCtrl.resetForProfileSwitch === "function") {
      interviewCtrl.resetForProfileSwitch();
    }
    if (typeof bookCtrl.resetForProfileSwitch === "function") {
      bookCtrl.resetForProfileSwitch();
    }
  }

  const buttons = document.querySelectorAll(".tab-btn");
  for (const btn of buttons) {
    btn.addEventListener("click", () => {
      const target = btn.dataset.tab;
      if (!target) {
        return;
      }
      if (target !== state.activeTab) {
        state.teardownActiveMedia();
      }
      setActiveTab(target);
      if (target === "book") {
        void bookCtrl.refresh();
      } else if (target === "memory") {
        void memoryCtrl.refresh();
      } else if (target === "settings") {
        void settingsCtrl.refresh();
      } else if (target === "interview") {
        void interviewCtrl.refresh();
      }
    });
  }

  window.addEventListener("pagehide", () => {
    state.teardownActiveMedia();
  });
  window.addEventListener("beforeunload", () => {
    state.teardownActiveMedia();
  });

  async function refreshAllViews() {
    await Promise.all([
      interviewCtrl.refresh(),
      bookCtrl.refresh(),
      memoryCtrl.refresh(),
      settingsCtrl.refresh(),
    ]);
  }

  state.onDataChanged = (source) => {
    if (source === "interview") {
      void memoryCtrl.refresh();
      void bookCtrl.refresh();
    } else if (source === "settings") {
      if (typeof interviewCtrl.refreshSettings === "function") {
        void interviewCtrl.refreshSettings();
      }
    }
  };

  state.openFocusedInterview = async ({ focusChapterId, focusAnnotationId }) => {
    if (state.activeTab !== "interview") {
      state.teardownActiveMedia();
    }
    setActiveTab("interview");
    await interviewCtrl.startFocusedSession({ focusChapterId, focusAnnotationId });
  };

  function renderProfileSelect() {
    if (!profileSelect) {
      return;
    }
    profileSelect.setAttribute("data-user-content", "true");
    const existing = Array.from(profileSelect.options);
    const matchesOrder =
      existing.length === state.profiles.length &&
      existing.every((opt, idx) => opt.value === state.profiles[idx].id);
    if (matchesOrder) {
      state.profiles.forEach((p, idx) => {
        existing[idx].textContent = `${p.display_name} (${formatLanguageName(p.preferred_language)})`;
        existing[idx].selected = p.id === state.profileId;
      });
      return;
    }
    profileSelect.replaceChildren();
    for (const p of state.profiles) {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = `${p.display_name} (${formatLanguageName(p.preferred_language)})`;
      if (p.id === state.profileId) {
        opt.selected = true;
      }
      profileSelect.appendChild(opt);
    }
  }

  if (uiLangSelect) {
    uiLangSelect.addEventListener("change", () => {
      const nextLang = setUiLang(uiLangSelect.value);
      window.dispatchEvent(
        new CustomEvent("biographer:uilang", { detail: { uiLang: nextLang } })
      );
      applyStaticI18n(document);
      renderProfileSelect();
      reapplyBannerI18n();
      for (const ctrl of [interviewCtrl, bookCtrl, memoryCtrl, settingsCtrl]) {
        if (ctrl && typeof ctrl.applyI18n === "function") {
          ctrl.applyI18n();
        }
      }
    });
  }

  async function reloadProfiles(preferredId = null) {
    const res = await listProfiles();
    let profiles = res.profiles || [];
    if (profiles.length === 0) {
      const created = await createProfile({
        display_name: "My Story",
        preferred_language: "hinglish",
        bio_note: t("app.defaultBioNote"),
      });
      profiles = [created];
    }
    state.profiles = profiles;

    const storedId = localStorage.getItem(STORAGE_KEY);
    const candidateId = preferredId || state.profileId || storedId;
    const match = profiles.find((p) => p.id === candidateId);
    const activeProfile = match || profiles[0];
    state.profileId = activeProfile.id;
    localStorage.setItem(STORAGE_KEY, state.profileId);
    renderProfileSelect();
    await refreshAllViews();
    syncDocumentLang(getUiLang());
  }
  state.reloadProfiles = reloadProfiles;

  profileSelect.addEventListener("change", async () => {
    resetAllForProfileSwitch();
    state.profileId = profileSelect.value;
    localStorage.setItem(STORAGE_KEY, state.profileId);
    const activeProfile = state.profiles.find((p) => p.id === state.profileId);
    await refreshAllViews();
    syncDocumentLang(getUiLang());
    if (activeProfile) {
      state.notifyStatusKey("app.statusSwitchedProfile", {
        name: activeProfile.display_name,
      });
    }
  });

  newProfileBtn.addEventListener("click", () => {
    newProfilePanel.classList.toggle("hidden");
    if (!newProfilePanel.classList.contains("hidden")) {
      newProfileName.focus();
    }
  });

  cancelNewProfileBtn.addEventListener("click", () => {
    newProfilePanel.classList.add("hidden");
  });

  newProfileForm.addEventListener("submit", async (evt) => {
    evt.preventDefault();
    const displayName = newProfileName.value.trim();
    if (!displayName) {
      return;
    }
    try {
      resetAllForProfileSwitch();
      const created = await createProfile({
        display_name: displayName,
        preferred_language: newProfileLang.value || "hinglish",
        bio_note: newProfileBio.value.trim(),
      });
      newProfileName.value = "";
      newProfileBio.value = "";
      newProfileLang.value = "hinglish";
      newProfilePanel.classList.add("hidden");
      await reloadProfiles(created.id);
      state.notifyStatusKey("app.statusCreatedProfile", {
        name: created.display_name,
      });
    } catch (err) {
      notifyStatusError(err, "app.errCreateProfile");
    }
  });

  try {
    const health = await fetchHealth();
    await reloadProfiles();
    state.notifyStatusKey("app.statusReady", {
      status: health.status,
      version: health.version,
    });
  } catch (err) {
    notifyStatusError(err, "app.errStartup");
  }
}

document.addEventListener("DOMContentLoaded", () => {
  void bootstrapApp();
});
