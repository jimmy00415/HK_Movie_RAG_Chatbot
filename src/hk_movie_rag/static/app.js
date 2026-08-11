"use strict";

import { createApiClient } from "./api.js";
import { mountChat } from "./chat.js";
import { mountGraphAtlas } from "./graph-atlas.js";

const CYTOSCAPE_MODULE_PATH = "/static/cytoscape-3.34.0.esm.min.mjs";

function requiredElement(document, selector) {
  const element = document.querySelector(selector);
  if (!element) throw new TypeError(`Missing application element: ${selector}`);
  return element;
}

async function resolveCytoscapeFactory(injectedFactory) {
  if (typeof injectedFactory === "function") return injectedFactory;
  const module = await import(CYTOSCAPE_MODULE_PATH);
  if (typeof module.default !== "function") {
    throw new TypeError("The local Cytoscape module is invalid.");
  }
  return module.default;
}

export async function bootstrapApp({
  document,
  fetchImpl,
  cytoscapeFactory,
  setTimer = globalThis.setTimeout,
} = {}) {
  if (!document || typeof document.querySelector !== "function") {
    throw new TypeError("An application document is required.");
  }
  if (typeof fetchImpl !== "function") {
    throw new TypeError("A fetch implementation is required.");
  }
  const api = createApiClient(fetchImpl);
  const accessPanel = requiredElement(document, "#access-panel");
  const accessForm = requiredElement(document, "#access-form");
  const accessCode = requiredElement(document, "#access-code");
  const accessError = requiredElement(document, "#access-error");
  const chatPanel = requiredElement(document, "#chat-panel");
  const graphPanel = requiredElement(document, "#graph-panel");
  const logoutButton = requiredElement(document, "#logout-button");
  const chatError = requiredElement(document, "#chat-error");
  const graphError = requiredElement(document, "#atlas-app-error");
  const releaseSummary = requiredElement(document, "#release-summary");
  const graphReleaseStatus = requiredElement(document, "#atlas-release-status");
  const listeners = [];
  let activeMount = null;
  let activeMode = null;
  let authGeneration = 0;
  let destroyed = false;

  function listen(element, eventName, listener) {
    element.addEventListener(eventName, listener);
    listeners.push([element, eventName, listener]);
  }

  function destroyActive({ reset = false } = {}) {
    if (!activeMount) return;
    if (reset) activeMount.reset?.();
    activeMount.destroy?.();
    activeMount = null;
    activeMode = null;
  }

  function clearModeErrors() {
    chatError.textContent = "";
    graphError.textContent = "";
  }

  function showLoggedOut() {
    accessPanel.hidden = false;
    chatPanel.hidden = true;
    graphPanel.hidden = true;
    logoutButton.hidden = true;
    logoutButton.disabled = false;
    releaseSummary.textContent = "";
    graphReleaseStatus.textContent = "";
    accessCode.focus();
  }

  function showAuthenticatedMode(mode) {
    accessPanel.hidden = true;
    chatPanel.hidden = mode !== "chat";
    graphPanel.hidden = mode !== "graph";
    logoutButton.hidden = false;
    logoutButton.disabled = false;
  }

  function expireSession() {
    if (destroyed) return;
    authGeneration += 1;
    destroyActive({ reset: true });
    showLoggedOut();
    accessError.textContent = "工作階段已結束，請重新登入。";
  }

  async function mountConfig(config, generation) {
    if (destroyed || generation !== authGeneration) return;
    destroyActive({ reset: true });
    clearModeErrors();
    if (config?.graph_enabled === true) {
      activeMode = "graph";
      showAuthenticatedMode("graph");
      try {
        const factory = await resolveCytoscapeFactory(cytoscapeFactory);
        if (destroyed || generation !== authGeneration) return;
        activeMount = mountGraphAtlas(graphPanel, {
          api,
          cytoscapeFactory: factory,
          initialConfig: config,
          onUnauthorized: expireSession,
        });
      } catch {
        if (destroyed || generation !== authGeneration) return;
        activeMount = null;
        graphError.textContent = "知識圖譜綁定未通過驗證，聊天不會作為替代來源。";
      }
      return;
    }

    if (config?.graph_enabled !== false) {
      activeMode = "graph";
      showAuthenticatedMode("graph");
      activeMount = null;
      graphError.textContent = "功能旗標未通過驗證，聊天不會作為替代來源。";
      return;
    }

    activeMode = "chat";
    showAuthenticatedMode("chat");
    activeMount = mountChat(chatPanel, {
      api,
      config,
      onUnauthorized: expireSession,
      setTimer,
    });
  }

  async function loadAuthenticatedHome(generation) {
    const config = await api.getConfig();
    if (destroyed || generation !== authGeneration) return;
    await mountConfig(config, generation);
  }

  listen(accessForm, "submit", async (event) => {
    event.preventDefault();
    const generation = ++authGeneration;
    accessError.textContent = "";
    const submittedCode = accessCode.value;
    accessCode.value = "";
    try {
      await api.createSession(submittedCode);
      if (destroyed || generation !== authGeneration) return;
      await loadAuthenticatedHome(generation);
    } catch (error) {
      if (destroyed || generation !== authGeneration) return;
      accessError.textContent = error?.status === 401
        ? "演示碼不正確。"
        : "暫時無法登入，請稍後再試。";
      showLoggedOut();
    }
  });

  listen(logoutButton, "click", async () => {
    const generation = ++authGeneration;
    logoutButton.disabled = true;
    clearModeErrors();
    try {
      await api.deleteSession();
      if (destroyed || generation !== authGeneration) return;
      destroyActive({ reset: true });
      showLoggedOut();
    } catch {
      if (destroyed || generation !== authGeneration) return;
      if (activeMode === "graph") {
        graphError.textContent = "暫時無法登出，請再試一次。";
      } else {
        chatError.textContent = "暫時無法登出，請再試一次。";
      }
    } finally {
      if (!destroyed && generation === authGeneration) logoutButton.disabled = false;
    }
  });

  const initialGeneration = ++authGeneration;
  try {
    await loadAuthenticatedHome(initialGeneration);
  } catch {
    if (!destroyed && initialGeneration === authGeneration) showLoggedOut();
  }

  return Object.freeze({
    destroy() {
      if (destroyed) return;
      destroyed = true;
      authGeneration += 1;
      destroyActive();
      for (const [element, eventName, listener] of listeners) {
        element.removeEventListener(eventName, listener);
      }
      listeners.length = 0;
    },
  });
}

if (
  typeof window !== "undefined"
  && window.document
  && typeof window.fetch === "function"
) {
  void bootstrapApp({
    document: window.document,
    fetchImpl: window.fetch.bind(window),
  });
}
