import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const scriptSource = await readFile(
  new URL("../src/hk_movie_rag/static/app.js", import.meta.url),
  "utf8",
);

class FakeElement {
  constructor(tagName = "div") {
    this.tagName = tagName;
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.textContent = "";
    this.children = [];
    this.listeners = new Map();
    this.attributes = new Map();
    this.dataset = {};
    this.replacement = null;
  }

  addEventListener(type, listener) {
    this.listeners.set(type, listener);
  }

  append(...children) {
    this.children.push(...children);
  }

  replaceChildren(...children) {
    this.children = children;
  }

  replaceWith(replacement) {
    this.replacement = replacement;
  }

  setAttribute(name, value) {
    this.attributes.set(name, value);
  }

  focus() {}

  async dispatch(type) {
    const listener = this.listeners.get(type);
    assert.equal(typeof listener, "function", `missing ${type} listener`);
    return listener({ preventDefault() {} });
  }
}

function response(status, payload = {}) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() {
      return payload;
    },
  };
}

async function boot() {
  const selectors = [
    "#access-panel",
    "#access-form",
    "#access-code",
    "#access-error",
    "#chat-panel",
    "#logout-button",
    "#question-form",
    "#question",
    "#ask-button",
    "#chat-status",
    "#chat-error",
    "#conversation",
    "#release-summary",
  ];
  const elements = Object.fromEntries(selectors.map((selector) => [selector, new FakeElement()]));
  let responder = async () => response(401);
  const context = vm.createContext({
    console,
    document: {
      querySelector(selector) {
        return elements[selector];
      },
      querySelectorAll() {
        return [];
      },
      createElement(tagName) {
        return new FakeElement(tagName);
      },
      createDocumentFragment() {
        return new FakeElement("fragment");
      },
    },
    fetch(path, options) {
      return responder(path, options);
    },
  });
  vm.runInContext(scriptSource, context, { filename: "app.js" });
  await new Promise((resolve) => setImmediate(resolve));
  return {
    context,
    elements,
    respondWith(nextResponder) {
      responder = nextResponder;
    },
  };
}

test("expired chat session shows the message on the now-visible login panel", async () => {
  const app = await boot();
  app.elements["#question"].value = "醉拳的導演是誰？";
  app.respondWith(async (path) => {
    assert.equal(path, "/api/chat");
    return response(401);
  });

  await app.elements["#question-form"].dispatch("submit");

  assert.equal(app.elements["#access-panel"].hidden, false);
  assert.equal(app.elements["#chat-panel"].hidden, true);
  assert.equal(app.elements["#access-error"].textContent, "工作階段已結束，請重新登入。");
});

test("failed logout keeps the authenticated UI visible", async () => {
  const app = await boot();
  app.elements["#access-panel"].hidden = true;
  app.elements["#chat-panel"].hidden = false;
  app.elements["#logout-button"].hidden = false;
  app.respondWith(async (path) => {
    assert.equal(path, "/api/session");
    return response(503);
  });

  await app.elements["#logout-button"].dispatch("click");

  assert.equal(app.elements["#access-panel"].hidden, true);
  assert.equal(app.elements["#chat-panel"].hidden, false);
  assert.equal(app.elements["#chat-error"].textContent, "暫時無法登出，請再試一次。");
});

test("poster load error replaces broken image with an accessible unavailable state", async () => {
  const app = await boot();
  const card = vm.runInContext(
    `renderMovie({
      movie_id: "1978_ZQ_001",
      chinese_title: "醉拳",
      english_title: "Drunken Master",
      release_date: "1978",
      director: "袁和平",
      cast: "成龍",
      genre: "動作",
      poster_url: "/api/posters/1978_ZQ_001"
    })`,
    app.context,
  );
  const image = card.children[0];

  await image.dispatch("error");

  assert.equal(image.replacement.textContent, "海報暫不可用");
  assert.equal(image.replacement.attributes.get("role"), "status");
  assert.equal(image.replacement.attributes.get("aria-label"), "醉拳海報暫不可用");
});
