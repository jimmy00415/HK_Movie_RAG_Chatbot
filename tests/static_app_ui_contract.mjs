import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { bootstrapApp } from "../src/hk_movie_rag/static/app.js";

const indexHtml = await readFile(
  new URL("../src/hk_movie_rag/static/index.html", import.meta.url),
  "utf8",
);
const stylesSource = await readFile(
  new URL("../src/hk_movie_rag/static/styles.css", import.meta.url),
  "utf8",
);
const explanationSource = await readFile(
  new URL("../src/hk_movie_rag/static/graph-explanation.js", import.meta.url),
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
    this._src = "";
    this.srcAssignments = [];
    this.focusCount = 0;
    this.checked = false;
    this.tabIndex = 0;
    this.ownerDocument = null;
  }

  get src() {
    return this._src;
  }

  set src(value) {
    this._src = value;
    this.srcAssignments.push(value);
  }

  addEventListener(type, listener) {
    this.listeners.set(type, listener);
  }

  removeEventListener(type, listener) {
    if (this.listeners.get(type) === listener) this.listeners.delete(type);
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

  getAttribute(name) {
    return this.attributes.get(name) ?? null;
  }

  removeAttribute(name) {
    this.attributes.delete(name);
  }

  focus() {
    this.focusCount += 1;
  }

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
    async text() {
      return status === 204 ? "" : JSON.stringify(payload);
    },
    async json() {
      return payload;
    },
  };
}

async function boot({
  initialResponder = async () => response(200, {
    graph_enabled: false,
    counts: { movies: 4658, movie_documents: 2 },
    embedding_dimension: 768,
  }),
} = {}) {
  const fixture = bootstrapDocumentFixture();
  const elements = {
    ...fixture.top,
    ...fixture.chat.elements,
    ...fixture.atlas.elements,
  };
  const timers = [];
  const timerDelays = [];
  let responder = initialResponder;
  const app = await bootstrapApp({
    document: fixture.document,
    fetchImpl(path, options) {
      return responder(path, options);
    },
    cytoscapeFactory: fakeCytoscapeHarness().factory,
    setTimer(callback, delay) {
      assert.equal(typeof callback, "function");
      assert.equal(Number.isFinite(delay) && delay > 0, true);
      timers.push(callback);
      timerDelays.push(delay);
      return timers.length;
    },
  });
  return {
    app,
    elements,
    respondWith(nextResponder) {
      responder = nextResponder;
    },
    runNextTimer() {
      const callback = timers.shift();
      assert.equal(typeof callback, "function", "missing scheduled timer");
      callback();
    },
    pendingTimers() {
      return timers.length;
    },
    timerDelays,
  };
}

test("authenticated bootstrap loads governed config and focuses the question", async () => {
  const requests = [];
  const app = await boot({
    initialResponder: async (path, options) => {
      requests.push({ path, options });
      assert.equal(path, "/api/config");
      return response(200, {
        graph_enabled: false,
        counts: { movies: 4658, movie_documents: 2 },
        embedding_dimension: 768,
      });
    },
  });

  assert.equal(requests.length, 1);
  assert.equal(requests[0].options.credentials, "same-origin");
  assert.equal(app.elements["#access-panel"].hidden, true);
  assert.equal(app.elements["#chat-panel"].hidden, false);
  assert.equal(app.elements["#logout-button"].hidden, false);
  assert.equal(app.elements["#release-summary"].textContent, "4,658 部電影 · 2 份深度文檔 · 768D");
  assert.equal(app.elements["#question"].focusCount, 1);
});

test("successful login posts the code, refreshes config, and resets the transcript", async () => {
  const app = await boot({ initialResponder: async () => response(401) });
  const requests = [];
  app.elements["#access-code"].value = "governed-demo";
  app.elements["#conversation"].replaceChildren(new FakeElement("article"));
  app.respondWith(async (path, options) => {
    requests.push({ path, options });
    if (path === "/api/session") return response(204);
    assert.equal(path, "/api/config");
    return response(200, {
      graph_enabled: false,
      counts: { movies: 4658, movie_documents: 2 },
      embedding_dimension: 768,
    });
  });

  await app.elements["#access-form"].dispatch("submit");

  assert.equal(requests.length, 2);
  assert.equal(requests[0].options.method, "POST");
  assert.equal(requests[0].options.credentials, "same-origin");
  assert.deepEqual(JSON.parse(requests[0].options.body), { access_code: "governed-demo" });
  assert.equal(app.elements["#access-code"].value, "");
  assert.equal(app.elements["#access-panel"].hidden, true);
  assert.equal(app.elements["#chat-panel"].hidden, false);
  assert.equal(app.elements["#conversation"].children.length, 1);
  assert.equal(app.elements["#conversation"].children[0].textContent, "答案會在這裡顯示，並附上資料庫引用。");
  assert.equal(app.elements["#question"].focusCount, 1);
});

test("rejected login clears the submitted secret and returns focus to access", async () => {
  const app = await boot({ initialResponder: async () => response(401) });
  app.elements["#access-code"].value = "wrong";
  app.respondWith(async (path, options) => {
    assert.equal(path, "/api/session");
    assert.equal(options.method, "POST");
    return response(401);
  });

  await app.elements["#access-form"].dispatch("submit");

  assert.equal(app.elements["#access-code"].value, "");
  assert.equal(app.elements["#access-error"].textContent, "演示碼不正確。");
  assert.equal(app.elements["#access-code"].focusCount >= 1, true);
});

test("unavailable login fails closed with controlled copy", async () => {
  const app = await boot({ initialResponder: async () => response(401) });
  app.elements["#access-code"].value = "never-retain-this";
  app.respondWith(async (path) => {
    assert.equal(path, "/api/session");
    return response(503);
  });

  await app.elements["#access-form"].dispatch("submit");

  assert.equal(app.elements["#access-code"].value, "");
  assert.equal(app.elements["#access-panel"].hidden, false);
  assert.equal(app.elements["#chat-panel"].hidden, true);
  assert.equal(app.elements["#access-error"].textContent, "暫時無法登入，請稍後再試。");
  assert.equal(app.elements["#access-code"].focusCount >= 1, true);
});

test("successful logout clears authenticated content and focuses access", async () => {
  const app = await boot();
  app.elements["#access-panel"].hidden = true;
  app.elements["#chat-panel"].hidden = false;
  app.elements["#logout-button"].hidden = false;
  app.elements["#release-summary"].textContent = "bound release";
  app.elements["#conversation"].replaceChildren(new FakeElement("article"));
  app.respondWith(async (path, options) => {
    assert.equal(path, "/api/session");
    assert.equal(options.method, "DELETE");
    assert.equal(options.credentials, "same-origin");
    return response(204);
  });

  await app.elements["#logout-button"].dispatch("click");

  assert.equal(app.elements["#access-panel"].hidden, false);
  assert.equal(app.elements["#chat-panel"].hidden, true);
  assert.equal(app.elements["#logout-button"].hidden, true);
  assert.equal(app.elements["#release-summary"].textContent, "");
  assert.equal(app.elements["#conversation"].children.length, 1);
  assert.equal(app.elements["#access-code"].focusCount >= 1, true);
});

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
  const existingTurn = new FakeElement("article");
  app.elements["#access-panel"].hidden = true;
  app.elements["#chat-panel"].hidden = false;
  app.elements["#logout-button"].hidden = false;
  app.elements["#conversation"].replaceChildren(existingTurn);
  app.respondWith(async (path) => {
    assert.equal(path, "/api/session");
    return response(503);
  });

  await app.elements["#logout-button"].dispatch("click");

  assert.equal(app.elements["#access-panel"].hidden, true);
  assert.equal(app.elements["#chat-panel"].hidden, false);
  assert.deepEqual(app.elements["#conversation"].children, [existingTurn]);
  assert.equal(app.elements["#logout-button"].disabled, false);
  assert.equal(app.elements["#chat-error"].textContent, "暫時無法登出，請再試一次。");
});

test("chat validates empty input and always restores loading state after 422", async () => {
  const app = await boot();
  let calls = 0;
  app.respondWith(async () => {
    calls += 1;
    return response(422);
  });
  const focusBefore = app.elements["#question"].focusCount;
  app.elements["#question"].value = "   ";

  await app.elements["#question-form"].dispatch("submit");

  assert.equal(calls, 0);
  assert.equal(app.elements["#chat-error"].textContent, "請先輸入問題。");
  assert.equal(app.elements["#question"].focusCount, focusBefore + 1);

  let finishRequest;
  const pendingResponse = new Promise((resolve) => {
    finishRequest = resolve;
  });
  app.respondWith(async (path) => {
    assert.equal(path, "/api/chat");
    calls += 1;
    return pendingResponse;
  });
  app.elements["#question"].value = "這個問題太長";
  const submission = app.elements["#question-form"].dispatch("submit");

  assert.equal(app.elements["#ask-button"].disabled, true);
  assert.equal(app.elements["#question"].disabled, true);
  assert.equal(app.elements["#chat-status"].textContent, "正在檢索受控資料並驗證引用…");
  finishRequest(response(422));
  await submission;

  assert.equal(calls, 1);
  assert.equal(app.elements["#ask-button"].disabled, false);
  assert.equal(app.elements["#question"].disabled, false);
  assert.equal(app.elements["#chat-status"].textContent, "");
  assert.equal(app.elements["#chat-error"].textContent, "問題格式不正確，請縮短後再試。");
});

test("new chat cancels a late answer and restores the input controls", async () => {
  const app = await boot();
  let finishRequest;
  const pendingResponse = new Promise((resolve) => {
    finishRequest = resolve;
  });
  app.respondWith(async (path) => {
    assert.equal(path, "/api/chat");
    return pendingResponse;
  });
  app.elements["#question"].value = "仍在等待的問題";
  const submission = app.elements["#question-form"].dispatch("submit");
  assert.equal(app.elements["#ask-button"].disabled, true);

  await app.elements["#new-chat-button"].dispatch("click");

  assert.equal(app.elements["#ask-button"].disabled, false);
  assert.equal(app.elements["#question"].disabled, false);
  assert.equal(app.elements["#chat-status"].textContent, "");
  finishRequest(response(200, {
    answer_markdown: "不應回寫",
    citations: [],
    movies: [],
  }));
  await submission;
  assert.equal(app.elements["#conversation"].children.length, 1);
  assert.equal(app.elements["#conversation"].children[0].textContent, "答案會在這裡顯示，並附上資料庫引用。");
});

test("session expiration during logout cannot leave the next logout control disabled", async () => {
  const app = await boot();
  let finishChat;
  let finishLogout;
  const chatResponse = new Promise((resolve) => { finishChat = resolve; });
  const logoutResponse = new Promise((resolve) => { finishLogout = resolve; });
  app.respondWith(async (path, options) => {
    if (path === "/api/chat") return chatResponse;
    assert.equal(path, "/api/session");
    assert.equal(options.method, "DELETE");
    return logoutResponse;
  });
  app.elements["#question"].value = "即將過期";
  const chatSubmission = app.elements["#question-form"].dispatch("submit");
  const logout = app.elements["#logout-button"].dispatch("click");

  finishChat(response(401));
  await chatSubmission;
  finishLogout(response(204));
  await logout;
  app.elements["#access-code"].value = "governed-demo";
  app.respondWith(async (path) => {
    if (path === "/api/session") return response(204);
    assert.equal(path, "/api/config");
    return response(200, {
      graph_enabled: false,
      counts: { movies: 4658, movie_documents: 2 },
      embedding_dimension: 768,
    });
  });

  await app.elements["#access-form"].dispatch("submit");

  assert.equal(app.elements["#logout-button"].hidden, false);
  assert.equal(app.elements["#logout-button"].disabled, false);
});

function posterAnswer(posterUrl, movieId = "1978_ZQ_001", title = "醉拳") {
  return {
    answer_markdown: "受控答案",
    citations: [],
    movies: [{
      movie_id: movieId,
      chinese_title: title,
      english_title: "Drunken Master",
      release_date: "1978",
      director: "袁和平",
      cast: "成龍",
      genre: "動作",
      tier: "S",
      pilot_movie: true,
      poster_url: posterUrl,
    }],
  };
}

async function renderPosterThroughChat(app, answer) {
  app.respondWith(async (path) => {
    assert.equal(path, "/api/chat");
    return response(200, answer);
  });
  app.elements["#question"].value = "海報測試";
  await app.elements["#question-form"].dispatch("submit");
  return app.elements["#conversation"].children[0].children[2].children[0];
}

test("poster load retries the exact governed path and can then succeed", async () => {
  const app = await boot();
  const image = await renderPosterThroughChat(
    app,
    posterAnswer("/api/posters/1978_ZQ_001"),
  );
  assert.deepEqual(image.srcAssignments, ["/api/posters/1978_ZQ_001"]);

  await image.dispatch("error");
  assert.equal(image.replacement, null);
  assert.equal(app.pendingTimers(), 1);
  app.runNextTimer();

  assert.equal(image.src, "/api/posters/1978_ZQ_001");
  assert.deepEqual(image.srcAssignments, [
    "/api/posters/1978_ZQ_001",
    "/api/posters/1978_ZQ_001",
  ]);
  await image.dispatch("load");
  await image.dispatch("error");
  assert.equal(app.pendingTimers(), 0);
  assert.equal(image.replacement, null);
  assert.deepEqual(app.timerDelays, [200]);
});

test("poster retry exhaustion stops after two retries with accessible final text", async () => {
  const app = await boot();
  const image = await renderPosterThroughChat(
    app,
    posterAnswer("/api/posters/1978_ZQ_001"),
  );

  await image.dispatch("error");
  app.runNextTimer();
  await image.dispatch("error");
  app.runNextTimer();
  await image.dispatch("error");

  assert.equal(app.pendingTimers(), 0);
  assert.deepEqual(app.timerDelays, [200, 500]);
  assert.deepEqual(image.srcAssignments, [
    "/api/posters/1978_ZQ_001",
    "/api/posters/1978_ZQ_001",
    "/api/posters/1978_ZQ_001",
  ]);
  assert.equal(image.replacement.textContent, "海報暫時無法載入");
  assert.equal(image.replacement.attributes.get("role"), "status");
  assert.equal(image.replacement.attributes.get("aria-label"), "醉拳海報暫時無法載入");
});

test("successful turns append bounded history while a failed turn preserves the transcript", async () => {
  const app = await boot();
  const requests = [];
  let calls = 0;
  app.respondWith(async (path, options) => {
    assert.equal(path, "/api/chat");
    requests.push(JSON.parse(options.body));
    calls += 1;
    if (calls === 3) return response(503);
    return response(200, {
      answer_markdown: `答案 ${calls}`,
      citations: [],
      movies: [{
        movie_id: `movie_${calls}`,
        chinese_title: `電影 ${calls}`,
        english_title: "",
        release_date: "2000",
        director: "導演",
        cast: "演員",
        genre: "類型",
        tier: "S",
        pilot_movie: false,
        poster_url: null,
      }],
    });
  });

  app.elements["#question"].value = "第一問";
  await app.elements["#question-form"].dispatch("submit");
  app.elements["#question"].value = "第二問";
  await app.elements["#question-form"].dispatch("submit");
  const successfulTurns = app.elements["#conversation"].children.slice();
  app.elements["#question"].value = "失敗問題";
  await app.elements["#question-form"].dispatch("submit");

  assert.deepEqual(requests[0], { question: "第一問", history: [] });
  assert.deepEqual(requests[1], {
    question: "第二問",
    history: [{ question: "第一問", answer: "答案 1", movie_ids: ["movie_1"] }],
  });
  assert.equal(successfulTurns.length, 2);
  assert.equal(successfulTurns[0].children[1].className, "answer-card");
  assert.equal(successfulTurns[0].children[2].className, "movie-card");
  assert.equal(app.elements["#conversation"].children.length, 2);
  assert.equal(app.elements["#chat-error"].textContent, "目前無法產生受引用支持的答案，請稍後再試。");
});

test("chat sends only the last four successful turns and eight canonical movie IDs per turn", async () => {
  const app = await boot();
  const requests = [];
  let call = 0;
  app.respondWith(async (path, options) => {
    assert.equal(path, "/api/chat");
    requests.push(JSON.parse(options.body));
    call += 1;
    return response(200, {
      answer_markdown: `答案 ${call}`,
      citations: [],
      movies: Array.from({ length: 10 }, (_, index) => ({
        movie_id: `movie_${call}_${index}`,
        chinese_title: `電影 ${call}-${index}`,
        english_title: "",
        release_date: "2000",
        director: "導演",
        cast: "演員",
        genre: "類型",
        tier: "S",
        pilot_movie: false,
        poster_url: null,
      })),
    });
  });

  for (let turn = 1; turn <= 6; turn += 1) {
    app.elements["#question"].value = `第 ${turn} 問`;
    await app.elements["#question-form"].dispatch("submit");
  }

  assert.deepEqual(
    requests[5].history.map(({ question }) => question),
    ["第 2 問", "第 3 問", "第 4 問", "第 5 問"],
  );
  for (const [index, historyTurn] of requests[5].history.entries()) {
    const answerNumber = index + 2;
    assert.deepEqual(
      historyTurn.movie_ids,
      Array.from({ length: 8 }, (_, movieIndex) => `movie_${answerNumber}_${movieIndex}`),
    );
  }
});

test("a successful answer renders governed movie and citation cards", async () => {
  const app = await boot();
  app.respondWith(async (path) => {
    assert.equal(path, "/api/chat");
    return response(200, {
      answer_markdown: "袁和平執導醉拳。 [movie:1978_ZQ_001:metadata]",
      movies: [{
        movie_id: "1978_ZQ_001",
        chinese_title: "醉拳",
        english_title: "Drunken Master",
        release_date: "1978",
        director: "袁和平",
        cast: "成龍",
        genre: "動作",
        tier: "S",
        pilot_movie: true,
        poster_url: "/api/posters/1978_ZQ_001",
      }],
      citations: [{
        citation_id: "movie:1978_ZQ_001:metadata",
        movie_id: "1978_ZQ_001",
        movie_title: "醉拳",
        page_number: null,
        excerpt: "導演：袁和平",
      }],
    });
  });
  app.elements["#question"].value = "醉拳的導演是誰？";

  await app.elements["#question-form"].dispatch("submit");

  const turn = app.elements["#conversation"].children[0];
  assert.equal(turn.children[2].className, "movie-card");
  assert.equal(turn.children[2].children[0].src, "/api/posters/1978_ZQ_001");
  const citationSection = turn.children[3];
  assert.equal(citationSection.className, "citation-section");
  assert.equal(citationSection.children[0].textContent, "引用（1）");
  const citationCard = citationSection.children[1];
  assert.equal(citationCard.className, "citation-card");
  assert.equal(citationCard.children[0].textContent, "醉拳 · 結構化資料");
  assert.equal(citationCard.children[1].textContent, "導演：袁和平");
  assert.equal(citationCard.children[2].textContent, "movie:1978_ZQ_001:metadata");
});

test("null poster reserves a placeholder without creating an image and new chat clears memory", async () => {
  const app = await boot();
  const placeholder = await renderPosterThroughChat(
    app,
    posterAnswer(null, "no_poster", "無海報電影"),
  );
  assert.equal(placeholder.tagName, "div");
  assert.equal(placeholder.textContent, "暂无海报");

  const foreignPosterApp = await boot();
  const rejectedPoster = await renderPosterThroughChat(
    foreignPosterApp,
    posterAnswer("https://example.invalid/poster.webp", "foreign_poster", "外部海報"),
  );
  assert.equal(rejectedPoster.tagName, "div");
  assert.equal(rejectedPoster.srcAssignments.length, 0);

  const focusBefore = app.elements["#question"].focusCount;
  app.elements["#chat-error"].textContent = "stale error";
  app.elements["#question"].value = "stale question";
  app.elements["#conversation"].replaceChildren(new FakeElement("article"));
  await app.elements["#new-chat-button"].dispatch("click");

  assert.equal(app.elements["#conversation"].children.length, 1);
  assert.equal(app.elements["#conversation"].children[0].textContent, "答案會在這裡顯示，並附上資料庫引用。");
  assert.equal(app.elements["#chat-error"].textContent, "");
  assert.equal(app.elements["#question"].value, "");
  assert.equal(app.elements["#question"].focusCount, focusBefore + 1);

  let nextRequest;
  app.respondWith(async (path, options) => {
    assert.equal(path, "/api/chat");
    nextRequest = JSON.parse(options.body);
    return response(200, { answer_markdown: "新答案", citations: [], movies: [] });
  });
  app.elements["#question"].value = "新問題";
  await app.elements["#question-form"].dispatch("submit");
  assert.deepEqual(nextRequest, { question: "新問題", history: [] });
});

function webResponse(status, body = "") {
  return {
    ok: status >= 200 && status < 300,
    status,
    async text() {
      return body;
    },
  };
}

const ORIGIN_ID = "movie:1978_ZQ_001";
const PERSON_ID = `person-name:${"b".repeat(64)}`;
const GENRE_ID = "genre:%E5%8B%95%E4%BD%9C";

test("API client maps every governed endpoint to same-origin requests", async () => {
  const { createApiClient } = await import("../src/hk_movie_rag/static/api.js");
  const requests = [];
  const api = createApiClient(async (path, options) => {
    requests.push({ path, options });
    if (path === "/api/session") return webResponse(204);
    return webResponse(200, JSON.stringify({ ok: true }));
  });
  const pathBody = {
    source_entity_id: ORIGIN_ID,
    target_entity_id: PERSON_ID,
    max_depth: 3,
    max_paths: 5,
  };

  await api.getConfig();
  await api.createSession("governed-demo");
  await api.deleteSession();
  await api.chat("第一問", [{ question: "先前", answer: "受控答案", movie_ids: [] }]);
  await api.searchGraph({
    query: "醉拳",
    entityTypes: ["movie", "person"],
    limit: 2,
    cursor: "signed cursor",
  });
  await api.getGraphEntity(GENRE_ID);
  await api.getGraphNeighborhood({ origin_entity_id: ORIGIN_ID });
  await api.getGraphPaths(pathBody);
  await api.getGraphRecommendations({ anchor_entity_id: ORIGIN_ID });
  await api.explainGraph({ question: "關係？", path_entity_ids: [], path_edge_ids: [] });

  assert.equal(requests.length, 10);
  for (const request of requests) {
    assert.equal(request.options.credentials, "same-origin");
  }
  assert.deepEqual(requests.map(({ path }) => path), [
    "/api/config",
    "/api/session",
    "/api/session",
    "/api/chat",
    "/api/graph/search?q=%E9%86%89%E6%8B%B3&entity_type=movie&entity_type=person&limit=2&cursor=signed+cursor",
    `/api/graph/entities/${GENRE_ID}`,
    "/api/graph/neighborhood",
    "/api/graph/paths",
    "/api/graph/recommendations",
    "/api/graph/explain",
  ]);
  assert.equal(requests[0].options.headers, undefined);
  assert.equal(requests[1].options.method, "POST");
  assert.equal(requests[1].options.headers["Content-Type"], "application/json");
  assert.deepEqual(JSON.parse(requests[1].options.body), { access_code: "governed-demo" });
  assert.equal(requests[2].options.method, "DELETE");
  assert.equal(requests[2].options.headers, undefined);
  assert.deepEqual(JSON.parse(requests[3].options.body), {
    question: "第一問",
    history: [{ question: "先前", answer: "受控答案", movie_ids: [] }],
  });
  assert.equal(requests[4].options.method, "GET");
  assert.equal(requests[5].path.includes("%25E5"), false);
  assert.deepEqual(JSON.parse(requests[7].options.body), pathBody);
  assert.equal(api.posterPath("1978_ZQ_001"), "/api/posters/1978_ZQ_001");
});

test("API client returns 204 and JSON but converts every non-JSON body to a safe typed error", async () => {
  const { ApiError, createApiClient } = await import("../src/hk_movie_rag/static/api.js");
  const responses = [
    webResponse(204),
    webResponse(200, JSON.stringify({ graph_enabled: false })),
    webResponse(200, "<html>provider internals</html>"),
    webResponse(503, "gs://private-bucket/object"),
  ];
  const api = createApiClient(async () => responses.shift());

  assert.equal(await api.deleteSession(), null);
  assert.deepEqual(await api.getConfig(), { graph_enabled: false });
  await assert.rejects(
    () => api.getConfig(),
    (error) => {
      assert.equal(error instanceof ApiError, true);
      assert.equal(error.status, 200);
      assert.equal(error.message.includes("provider internals"), false);
      return true;
    },
  );
  await assert.rejects(
    () => api.getConfig(),
    (error) => {
      assert.equal(error instanceof ApiError, true);
      assert.equal(error.status, 503);
      assert.equal(error.message.includes("private-bucket"), false);
      return true;
    },
  );
});

test("API client drains a successful 204 session response exactly once before returning null", async () => {
  const { createApiClient } = await import("../src/hk_movie_rag/static/api.js");
  let bodyReads = 0;
  const api = createApiClient(async () => ({
    ok: true,
    status: 204,
    async text() {
      bodyReads += 1;
      return "";
    },
  }));

  assert.equal(await api.createSession("governed-demo"), null);
  assert.equal(bodyReads, 1);
});

test("API client rejects noncanonical entity and poster IDs before constructing paths", async () => {
  const { createApiClient } = await import("../src/hk_movie_rag/static/api.js");
  let requests = 0;
  const api = createApiClient(async () => {
    requests += 1;
    return webResponse(200, "{}");
  });

  await assert.rejects(() => api.getGraphEntity("genre:%e5%8b%95"), /canonical entity id/i);
  for (const pathLikeSeparator of [
    "genre:%2F",
    "genre:%5C",
    "genre:%EF%BC%8F",
    "genre:%EF%BC%BC",
    "genre:%E2%88%95",
    "genre:%E2%81%84",
    "genre:%E2%A7%B5",
  ]) {
    await assert.rejects(
      () => api.getGraphEntity(pathLikeSeparator),
      /canonical entity id/i,
    );
  }
  await assert.rejects(() => api.getGraphEntity("genre:."), /canonical entity id/i);
  await assert.rejects(() => api.getGraphEntity("gs://private-bucket/object"), /canonical entity id/i);
  assert.throws(() => api.posterPath("../private"), /movie id/i);
  await api.getGraphEntity("movie:.governed");
  assert.equal(requests, 1);
});

function chatRootFixture() {
  const selectors = [
    "#new-chat-button",
    "#question-form",
    "#question",
    "#ask-button",
    "#chat-status",
    "#chat-error",
    "#conversation",
    "#release-summary",
  ];
  const elements = Object.fromEntries(selectors.map((selector) => [selector, new FakeElement()]));
  const example = new FakeElement("button");
  example.dataset.question = "醉拳的導演是誰？";
  const ownerDocument = {
    createElement(tagName) {
      return new FakeElement(tagName);
    },
  };
  return {
    elements,
    root: {
      ownerDocument,
      querySelector(selector) {
        return elements[selector];
      },
      querySelectorAll(selector) {
        return selector === "[data-question]" ? [example] : [];
      },
    },
    example,
  };
}

test("mountChat owns legacy interaction state and removes listeners on destroy", async () => {
  const { mountChat } = await import("../src/hk_movie_rag/static/chat.js");
  const fixture = chatRootFixture();
  const calls = [];
  const mounted = mountChat(fixture.root, {
    api: {
      async chat(question, history) {
        calls.push({ question, history });
        return {
          answer_markdown: "袁和平執導醉拳。",
          movies: [],
          citations: [],
        };
      },
      posterPath(movieId) {
        return `/api/posters/${movieId}`;
      },
    },
    config: {
      counts: { movies: 4658, movie_documents: 2 },
      embedding_dimension: 768,
    },
    onUnauthorized() {
      assert.fail("the successful turn must not expire the session");
    },
  });

  assert.equal(fixture.elements["#release-summary"].textContent, "4,658 部電影 · 2 份深度文檔 · 768D");
  assert.equal(fixture.elements["#question"].focusCount, 1);
  await fixture.example.dispatch("click");
  assert.equal(fixture.elements["#question"].value, "醉拳的導演是誰？");
  await fixture.elements["#question-form"].dispatch("submit");
  assert.deepEqual(calls, [{ question: "醉拳的導演是誰？", history: [] }]);
  assert.equal(fixture.elements["#conversation"].children.length, 1);
  assert.equal(fixture.elements["#conversation"].children[0].className, "conversation-turn");

  mounted.destroy();
  assert.equal(fixture.elements["#question-form"].listeners.has("submit"), false);
  assert.equal(fixture.example.listeners.has("click"), false);
});

function fakeCytoscapeHarness() {
  const calls = {
    options: null,
    on: [],
    off: [],
    added: [],
    layouts: [],
    fit: 0,
    reset: 0,
    destroy: 0,
    removed: 0,
    removedIds: [],
    classUpdates: [],
    fullRemovals: 0,
    batches: 0,
  };
  let nodeHandler = null;
  const elementsById = new Map();

  function addElement(spec) {
    const id = spec.data.id;
    assert.equal(elementsById.has(id), false, `duplicate Cytoscape element ${id}`);
    let currentClasses = spec.classes || "";
    const element = {
      length: 1,
      spec,
      position: { x: elementsById.size * 10, y: elementsById.size * 5 },
      classes(value) {
        if (value === undefined) return currentClasses;
        currentClasses = value;
        calls.classUpdates.push([id, value]);
        return element;
      },
      remove() {
        if (elementsById.delete(id)) {
          calls.removed += 1;
          calls.removedIds.push(id);
        }
      },
    };
    elementsById.set(id, element);
  }

  const cy = {
    on(eventName, selector, handler) {
      calls.on.push([eventName, selector]);
      nodeHandler = handler;
    },
    off(eventName, selector, handler) {
      calls.off.push([eventName, selector]);
      if (handler === nodeHandler) nodeHandler = null;
    },
    batch(callback) {
      calls.batches += 1;
      callback();
    },
    elements() {
      return {
        remove() {
          calls.removed += 1;
          calls.fullRemovals += 1;
          elementsById.clear();
        },
      };
    },
    getElementById(id) {
      return elementsById.get(id) || {
        length: 0,
        classes() {},
        remove() {},
      };
    },
    add(elements) {
      calls.added.push(elements);
      for (const spec of elements) addElement(spec);
    },
    layout(options) {
      calls.layouts.push(options);
      return { run() {} };
    },
    fit() {
      calls.fit += 1;
    },
    reset() {
      calls.reset += 1;
    },
    destroy() {
      calls.destroy += 1;
    },
  };
  return {
    calls,
    factory(options) {
      calls.options = options;
      return cy;
    },
    element(id) {
      return elementsById.get(id) || null;
    },
    activateNode(entityId) {
      assert.equal(typeof nodeHandler, "function", "node activation handler not registered");
      nodeHandler({ target: { data(name) { return name === "id" ? entityId : undefined; } } });
    },
  };
}

test("graph canvas renders canonical direction and node activation only inspects", async () => {
  const { createGraphCanvas } = await import("../src/hk_movie_rag/static/graph-canvas.js");
  const cytoscape = fakeCytoscapeHarness();
  const inspected = [];
  const canvas = createGraphCanvas({
    cytoscapeFactory: cytoscape.factory,
    container: new FakeElement("div"),
    onInspectEntity(entityId) {
      inspected.push(entityId);
    },
  });
  const state = {
    nodesById: new Map([
      [ORIGIN_ID, { entity_id: ORIGIN_ID, entity_type: "movie", canonical_label: "醉拳" }],
      [PERSON_ID, { entity_id: PERSON_ID, entity_type: "person", canonical_label: "成龍" }],
    ]),
    edgesById: new Map([["3".repeat(64), {
      edge_id: "3".repeat(64),
      predicate: "ACTED_IN",
      subject_entity_id: PERSON_ID,
      object_entity_id: ORIGIN_ID,
    }]]),
    selectedEntityId: PERSON_ID,
    path: { entityIds: [ORIGIN_ID], edgeIds: [] },
    predicateFilters: new Set(["ACTED_IN"]),
  };

  canvas.setReducedMotion(true);
  canvas.render(state);

  assert.deepEqual(cytoscape.calls.on, [["tap", "node"]]);
  assert.equal(cytoscape.calls.batches, 1);
  assert.equal(cytoscape.calls.removed, 0);
  assert.equal(cytoscape.calls.fullRemovals, 0);
  assert.equal(cytoscape.calls.added.length, 1);
  const elements = cytoscape.calls.added[0];
  const renderedEdge = elements.find((item) => item.group === "edges");
  assert.equal(renderedEdge.data.source, PERSON_ID);
  assert.equal(renderedEdge.data.target, ORIGIN_ID);
  const selectedNode = elements.find((item) => item.data.id === PERSON_ID);
  const terminalNode = elements.find((item) => item.data.id === ORIGIN_ID);
  assert.equal(selectedNode.classes.includes("is-selected"), true);
  assert.equal(terminalNode.classes.includes("is-terminal"), true);
  assert.equal(cytoscape.calls.layouts[0].animate, false);
  assert.equal(cytoscape.calls.layouts[0].randomize, false);
  assert.equal(cytoscape.calls.layouts[0].maxSimulationTime <= 1000, true);
  assert.equal(JSON.stringify(cytoscape.calls.options).includes("image"), false);

  const retainedMovie = cytoscape.element(ORIGIN_ID);
  const retainedPerson = cytoscape.element(PERSON_ID);
  const retainedPosition = retainedPerson.position;
  const styledState = {
    ...state,
    selectedEntityId: ORIGIN_ID,
    path: { entityIds: [ORIGIN_ID, PERSON_ID], edgeIds: ["3".repeat(64)] },
  };
  canvas.render(styledState);
  assert.equal(cytoscape.element(ORIGIN_ID), retainedMovie);
  assert.equal(cytoscape.element(PERSON_ID), retainedPerson);
  assert.equal(cytoscape.element(PERSON_ID).position, retainedPosition);
  assert.match(cytoscape.element(ORIGIN_ID).classes(), /is-selected/);
  assert.match(cytoscape.element(PERSON_ID).classes(), /is-terminal/);
  assert.match(cytoscape.element("3".repeat(64)).classes(), /is-committed/);
  assert.equal(cytoscape.calls.added.length, 1);
  assert.equal(cytoscape.calls.removed, 0);
  assert.equal(cytoscape.calls.layouts.length, 1);

  canvas.render({
    ...state,
    predicateFilters: new Set(["DIRECTED_BY"]),
  });
  assert.equal(cytoscape.element("3".repeat(64)), null);
  assert.deepEqual(cytoscape.calls.removedIds, ["3".repeat(64)]);
  assert.equal(cytoscape.calls.layouts.length, 1);

  canvas.render(state);
  assert.notEqual(cytoscape.element("3".repeat(64)), null);
  assert.equal(cytoscape.calls.added.length, 2);
  assert.equal(cytoscape.calls.layouts.length, 1);

  const expandedState = {
    ...state,
    nodesById: new Map([
      ...state.nodesById,
      [GENRE_ID, { entity_id: GENRE_ID, entity_type: "genre", canonical_label: "動作" }],
    ]),
  };
  canvas.render(expandedState);
  assert.notEqual(cytoscape.element(GENRE_ID), null);
  assert.equal(cytoscape.calls.layouts.length, 2);
  assert.equal(cytoscape.calls.fullRemovals, 0);

  cytoscape.activateNode(PERSON_ID);
  assert.deepEqual(inspected, [PERSON_ID]);
  assert.deepEqual(state.path, { entityIds: [ORIGIN_ID], edgeIds: [] });

  canvas.fit();
  canvas.reset();
  canvas.destroy();
  assert.equal(cytoscape.calls.fit, 1);
  assert.equal(cytoscape.calls.reset, 1);
  assert.deepEqual(cytoscape.calls.off, [["tap", "node"]]);
  assert.equal(cytoscape.calls.destroy, 1);
});

const GRAPH_DIGEST = "a".repeat(64);
const GRAPH_API_BINDING = Object.freeze({
  projection_id: "v1.2-kg1",
  projection_digest: GRAPH_DIGEST,
  rag_release_id: "v1.2-demo",
});
const GRAPH_CONFIG = Object.freeze({
  graph_enabled: true,
  graph_projection_id: "v1.2-kg1",
  graph_projection_sha256: GRAPH_DIGEST,
  rag_release_id: "v1.2-demo",
});

function graphMovie(entityId = ORIGIN_ID, label = "醉拳") {
  const movieId = entityId.slice("movie:".length);
  return {
    ...GRAPH_API_BINDING,
    entity_id: entityId,
    entity_type: "movie",
    canonical_label: label,
    identity_status: "authoritative",
    identity_caveat: null,
    movie_payload_sha256: "d".repeat(64),
    evidence_set_sha256: null,
    aliases: [],
    movie_payload: {
      record_kind: "movie",
      movie_id: movieId,
      chinese_title: label,
      english_title: "Drunken Master",
      release_date: "1978",
      production_region: "香港",
      director: "袁和平",
      screenwriter: "",
      cast: "成龍",
      genre: "動作",
      runtime_minutes: "",
      production_company: "",
      data_source: "Release v1.2",
    },
    poster_url: null,
  };
}

function graphPerson(label = "成龍") {
  return {
    ...GRAPH_API_BINDING,
    entity_id: PERSON_ID,
    entity_type: "person",
    canonical_label: label,
    identity_status: "name_only",
    identity_caveat:
      "Matched by exact governed credit name within this Release; same-name people may be combined.",
    movie_payload_sha256: null,
    evidence_set_sha256: "e".repeat(64),
    aliases: [],
    movie_payload: null,
    poster_url: null,
  };
}

function actedEdge() {
  return {
    ...GRAPH_API_BINDING,
    edge_id: "3".repeat(64),
    predicate: "ACTED_IN",
    subject_entity_id: PERSON_ID,
    object_entity_id: ORIGIN_ID,
    source_movie_id: "1978_ZQ_001",
    source_field: "cast",
    source_value_sha256: "1".repeat(64),
    occurrence_count: 1,
    edge_payload_sha256: "2".repeat(64),
  };
}

function directedEdge() {
  return {
    ...GRAPH_API_BINDING,
    edge_id: "1".repeat(64),
    predicate: "DIRECTED_BY",
    subject_entity_id: ORIGIN_ID,
    object_entity_id: PERSON_ID,
    source_movie_id: "1978_ZQ_001",
    source_field: "director",
    source_value_sha256: "4".repeat(64),
    occurrence_count: 1,
    edge_payload_sha256: "5".repeat(64),
  };
}

function atlasRootFixture() {
  const selectors = [
    "#atlas-search-form",
    "#atlas-search",
    "#atlas-search-status",
    "#atlas-search-results",
    "#atlas-search-more",
    "#atlas-release-status",
    "#atlas-app-error",
    "#graph-canvas",
    "#relationship-list",
    "#atlas-inspector",
    "#atlas-inspector-sheet",
    "#atlas-inspector-open",
    "#atlas-inspector-close",
    "#atlas-breadcrumb",
    "#atlas-back",
    "#atlas-clear",
    "#atlas-path-status",
    "#atlas-fit",
    "#atlas-reset",
    "#atlas-expand",
    "#atlas-neighborhood-more",
    "#atlas-path-start",
    "#atlas-path-start-search",
    "#atlas-path-start-results",
    "#atlas-path-start-status",
    "#atlas-path-end",
    "#atlas-path-end-search",
    "#atlas-path-end-results",
    "#atlas-path-end-status",
    "#atlas-path-find",
    "#atlas-path-results",
    "#atlas-path-finder-status",
    "#atlas-explanation",
  ];
  const elements = Object.fromEntries(selectors.map((selector) => [selector, new FakeElement()]));
  const filters = ["ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"].map((predicate) => {
    const input = new FakeElement("input");
    input.dataset.predicateFilter = predicate;
    input.checked = true;
    return input;
  });
  const ownerDocument = {
    createElement(tagName) {
      const element = new FakeElement(tagName);
      element.ownerDocument = ownerDocument;
      return element;
    },
    defaultView: {
      matchMedia() {
        return { matches: true };
      },
    },
  };
  for (const element of Object.values(elements)) element.ownerDocument = ownerDocument;
  for (const filter of filters) filter.ownerDocument = ownerDocument;
  const root = {
    ownerDocument,
    querySelector(selector) {
      return elements[selector];
    },
    querySelectorAll(selector) {
      return selector === "[data-predicate-filter]" ? filters : [];
    },
  };
  return { root, elements, filters };
}

function findDescendant(element, predicate) {
  if (predicate(element)) return element;
  for (const child of element.children || []) {
    const match = findDescendant(child, predicate);
    if (match) return match;
  }
  return null;
}

function graphSearchResponse({ items, cursor = null } = {}) {
  return {
    ...GRAPH_API_BINDING,
    items: items || [{
      entity: graphMovie(),
      match_kind: "exact_source_label",
      matched_aliases: [],
      simplified_collision: false,
    }],
    next_cursor: cursor,
    has_more: cursor !== null,
  };
}

function graphNeighborhoodResponse(body, { cursor = null, groups } = {}) {
  return {
    ...GRAPH_API_BINDING,
    origin_entity_id: body.origin_entity_id,
    expanded_entity_id: body.expanded_entity_id,
    groups: groups ?? [],
    next_cursor: cursor,
    has_more: cursor !== null,
  };
}

async function mountAtlasWithSeededFacts(nextSearch, { onUnauthorized = () => {} } = {}) {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasRootFixture();
  let searchCalls = 0;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph(criteria) {
        searchCalls += 1;
        if (searchCalls === 1) return graphSearchResponse({ cursor: "seed-search-next" });
        return nextSearch(criteria, searchCalls);
      },
      async getGraphEntity() {
        return { ...GRAPH_API_BINDING, entity: graphMovie() };
      },
      async getGraphNeighborhood(body) {
        return graphNeighborhoodResponse(body, {
          cursor: "seed-neighbor-next",
          groups: [{ entity: graphPerson(), edges: [actedEdge()] }],
        });
      },
    },
    cytoscapeFactory: fakeCytoscapeHarness().factory,
    initialConfig: GRAPH_CONFIG,
    onUnauthorized,
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = findDescendant(
    fixture.elements["#atlas-search-results"],
    (element) => element.dataset.entityId === ORIGIN_ID,
  );
  await candidate.dispatch("click");
  return { atlas, fixture };
}

function assertSeededAtlasFacts(fixture) {
  assert.equal(fixture.elements["#atlas-release-status"].textContent, "v1.2-demo · v1.2-kg1");
  assert.equal(fixture.elements["#atlas-breadcrumb"].children.length, 1);
  assert.equal(
    findDescendant(
      fixture.elements["#atlas-inspector"],
      (element) => element.textContent === "醉拳",
    ) !== null,
    true,
  );
  assert.equal(
    findDescendant(
      fixture.elements["#relationship-list"],
      (element) => element.className === "relationship-item",
    ) !== null,
    true,
  );
}

function assertAtlasFactsCleared(fixture) {
  assert.equal(fixture.elements["#atlas-release-status"].textContent, "");
  assert.equal(fixture.elements["#atlas-search-results"].children.length, 0);
  assert.equal(fixture.elements["#atlas-breadcrumb"].children.length, 0);
  assert.equal(fixture.elements["#atlas-path-status"].textContent, "0 / 3");
  assert.equal(
    findDescendant(
      fixture.elements["#atlas-inspector"],
      (element) => element.textContent === "醉拳",
    ),
    null,
  );
  assert.equal(
    findDescendant(
      fixture.elements["#relationship-list"],
      (element) => element.className === "relationship-item",
    ),
    null,
  );
  assert.equal(fixture.elements["#atlas-search-more"].hidden, true);
  assert.equal(fixture.elements["#atlas-neighborhood-more"].hidden, true);
}

for (const [failureName, nextSearch] of [
  ["a 503 response", () => {
    const error = new Error("provider internals");
    error.status = 503;
    throw error;
  }],
  ["a network failure", () => {
    const error = new Error("private network detail");
    error.status = 0;
    throw error;
  }],
  ["an indistinguishable 404 response", () => {
    const error = new Error("graph route or entity not found");
    error.status = 404;
    throw error;
  }],
  ["a cross-binding response", () => ({
    ...graphSearchResponse(),
    projection_digest: "9".repeat(64),
  })],
  ["a malformed nested entity", () => {
    const entity = graphMovie();
    entity.movie_payload.record_kind = "forged";
    return graphSearchResponse({
      items: [{
        entity,
        match_kind: "exact_source_label",
        matched_aliases: [],
        simplified_collision: false,
      }],
    });
  }],
]) {
  test(`Graph Atlas clears every rendered fact after ${failureName}`, async () => {
    const { atlas, fixture } = await mountAtlasWithSeededFacts(nextSearch);
    assertSeededAtlasFacts(fixture);

    fixture.elements["#atlas-search"].value = "另一個查詢";
    await fixture.elements["#atlas-search-form"].dispatch("submit");

    assertAtlasFactsCleared(fixture);
    assert.equal(fixture.elements["#atlas-app-error"].textContent.length > 0, true);
    assert.equal(
      /provider internals|private network detail/.test(
        fixture.elements["#atlas-app-error"].textContent,
      ),
      false,
    );
    atlas.destroy();
  });
}

test("Graph Atlas restores its verified release label only after a verified retry", async () => {
  let calls = 0;
  const { atlas, fixture } = await mountAtlasWithSeededFacts(() => {
    calls += 1;
    if (calls === 1) {
      const error = new Error("provider internals");
      error.status = 503;
      throw error;
    }
    return graphSearchResponse();
  });

  fixture.elements["#atlas-search"].value = "失敗查詢";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  assertAtlasFactsCleared(fixture);

  fixture.elements["#atlas-search"].value = "已驗證重試";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  assert.equal(fixture.elements["#atlas-release-status"].textContent, "v1.2-demo · v1.2-kg1");
  assert.notEqual(
    findDescendant(
      fixture.elements["#atlas-search-results"],
      (element) => element.dataset.entityId === ORIGIN_ID,
    ),
    null,
  );
  atlas.destroy();
});

test("Graph Atlas retains verified graph facts for an explicit 422 request error", async () => {
  const { atlas, fixture } = await mountAtlasWithSeededFacts(() => {
    const error = new Error("invalid user query");
    error.status = 422;
    throw error;
  });
  assertSeededAtlasFacts(fixture);

  fixture.elements["#atlas-search"].value = "不合法查詢";
  await fixture.elements["#atlas-search-form"].dispatch("submit");

  assertSeededAtlasFacts(fixture);
  assert.equal(fixture.elements["#atlas-search-results"].children.length, 0);
  atlas.destroy();
});

test("Graph Atlas expires its authenticated surface after a 401", async () => {
  let unauthorizedCalls = 0;
  const { atlas, fixture } = await mountAtlasWithSeededFacts(
    () => {
      const error = new Error("expired session");
      error.status = 401;
      throw error;
    },
    { onUnauthorized: () => { unauthorizedCalls += 1; } },
  );

  fixture.elements["#atlas-search"].value = "需要登入";
  await fixture.elements["#atlas-search-form"].dispatch("submit");

  assert.equal(unauthorizedCalls, 1);
  atlas.destroy();
});

test("Graph Atlas requires explicit candidate selection and exact-edge follow", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasRootFixture();
  const cytoscape = fakeCytoscapeHarness();
  const calls = { search: [], detail: [], neighborhood: [] };
  const api = {
    async searchGraph(criteria) {
      calls.search.push(structuredClone(criteria));
      if (criteria.cursor === "search-next") {
        return graphSearchResponse({
          items: [{
            entity: graphPerson("袁和平"),
            match_kind: "prefix",
            matched_aliases: [],
            simplified_collision: false,
          }],
        });
      }
      return graphSearchResponse({ cursor: "search-next" });
    },
    async getGraphEntity(entityId) {
      calls.detail.push(entityId);
      return { ...GRAPH_API_BINDING, entity: graphMovie() };
    },
    async getGraphNeighborhood(body) {
      calls.neighborhood.push(structuredClone(body));
      if (body.cursor === "neighbor-next" || body.expanded_entity_id === PERSON_ID) {
        return graphNeighborhoodResponse(body);
      }
      return graphNeighborhoodResponse(body, {
        cursor: "neighbor-next",
        groups: [{ entity: graphPerson(), edges: [actedEdge()] }],
      });
    },
  };
  const atlas = mountGraphAtlas(fixture.root, {
    api,
    cytoscapeFactory: cytoscape.factory,
    initialConfig: GRAPH_CONFIG,
  });

  assert.equal(fixture.elements["#relationship-list"].hidden, false);
  assert.equal(fixture.elements["#relationship-list"].getAttribute("aria-hidden"), null);
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");

  assert.deepEqual(calls.search, [{
    query: "醉拳",
    entityTypes: ["movie", "person", "genre"],
    limit: 20,
    cursor: null,
  }]);
  assert.equal(calls.detail.length, 0, "one result must not auto-select");
  assert.equal(calls.neighborhood.length, 0, "search alone must not mutate the graph");
  const candidateButton = findDescendant(
    fixture.elements["#atlas-search-results"],
    (element) => element.dataset.entityId === ORIGIN_ID,
  );
  assert.notEqual(candidateButton, null);
  await candidateButton.dispatch("click");

  assert.deepEqual(calls.detail, [ORIGIN_ID]);
  assert.deepEqual(calls.neighborhood[0], {
    origin_entity_id: ORIGIN_ID,
    expanded_entity_id: ORIGIN_ID,
    path: { entity_ids: [ORIGIN_ID], edge_ids: [] },
    predicates: ["ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"],
    page_size: 30,
    cursor: null,
  });
  assert.equal(fixture.elements["#atlas-neighborhood-more"].hidden, false);
  const initialRelationship = findDescendant(
    fixture.elements["#relationship-list"],
    (element) => element.dataset.edgeId === actedEdge().edge_id,
  );
  assert.equal(initialRelationship.tabIndex, -1);
  assert.equal(initialRelationship.focusCount, 1);
  assert.equal(fixture.elements["#relationship-list"].focusCount, 0);
  assert.equal(fixture.elements["#atlas-path-status"].textContent, "0 / 3");
  assert.equal(fixture.elements["#atlas-breadcrumb"].children[0].tagName, "li");

  const detachedFollowButton = findDescendant(
    fixture.elements["#relationship-list"],
    (element) => element.dataset.adjacentEntityId === PERSON_ID,
  );
  const inspectButton = findDescendant(
    fixture.elements["#relationship-list"],
    (element) => element.dataset.inspectEntityId === PERSON_ID,
  );
  assert.notEqual(inspectButton, null, "the list-first explorer needs an inspect action");
  await inspectButton.dispatch("click");
  assert.equal(fixture.elements["#atlas-path-status"].textContent, "0 / 3");
  assert.equal(
    findDescendant(
      fixture.elements["#atlas-inspector"],
      (element) => element.textContent === "成龍",
    ) !== null,
    true,
  );
  assert.equal(detachedFollowButton.listeners.has("click"), false);

  cytoscape.activateNode(PERSON_ID);
  assert.equal(fixture.elements["#atlas-path-status"].textContent, "0 / 3");
  assert.equal(cytoscape.calls.layouts.at(-1).randomize, false);
  assert.equal(
    findDescendant(
      fixture.elements["#atlas-inspector"],
      (element) => element.textContent === "成龍",
    ) !== null,
    true,
  );

  const followButton = findDescendant(
    fixture.elements["#relationship-list"],
    (element) => (
      element.dataset.edgeId === actedEdge().edge_id
      && element.dataset.adjacentEntityId === PERSON_ID
    ),
  );
  assert.notEqual(followButton, null);
  assert.equal(followButton.dataset.adjacentEntityId, PERSON_ID);
  await followButton.dispatch("click");
  assert.equal(fixture.elements["#atlas-path-status"].textContent, "1 / 3");
  assert.equal(fixture.elements["#atlas-neighborhood-more"].hidden, true);

  await fixture.elements["#atlas-expand"].dispatch("click");
  assert.deepEqual(calls.neighborhood.at(-1), {
    origin_entity_id: ORIGIN_ID,
    expanded_entity_id: PERSON_ID,
    path: { entity_ids: [ORIGIN_ID, PERSON_ID], edge_ids: [actedEdge().edge_id] },
    predicates: ["ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"],
    page_size: 30,
    cursor: null,
  });

  await fixture.elements["#atlas-search-more"].dispatch("click");
  assert.equal(calls.search.at(-1).cursor, "search-next");
  atlas.destroy();
  assert.equal(cytoscape.calls.destroy, 1);
});

test("Graph Atlas focuses the first group from each nonempty neighborhood page", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasRootFixture();
  let neighborhoodCalls = 0;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() {
        return graphSearchResponse();
      },
      async getGraphEntity() {
        return { ...GRAPH_API_BINDING, entity: graphMovie() };
      },
      async getGraphNeighborhood(body) {
        neighborhoodCalls += 1;
        if (neighborhoodCalls === 1) {
          return graphNeighborhoodResponse(body, {
            cursor: "neighbor-page-2",
            groups: [{ entity: graphPerson(), edges: [actedEdge()] }],
          });
        }
        if (neighborhoodCalls === 2) {
          assert.equal(body.cursor, "neighbor-page-2");
          return graphNeighborhoodResponse(body, {
            cursor: "neighbor-page-3",
            groups: [{ entity: graphPerson(), edges: [directedEdge()] }],
          });
        }
        assert.equal(body.cursor, "neighbor-page-3");
        return graphNeighborhoodResponse(body);
      },
    },
    cytoscapeFactory: fakeCytoscapeHarness().factory,
    initialConfig: GRAPH_CONFIG,
  });

  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = findDescendant(
    fixture.elements["#atlas-search-results"],
    (element) => element.dataset.entityId === ORIGIN_ID,
  );
  await candidate.dispatch("click");
  const firstPageItem = findDescendant(
    fixture.elements["#relationship-list"],
    (element) => element.dataset.edgeId === actedEdge().edge_id,
  );
  assert.equal(firstPageItem.tabIndex, -1);
  assert.equal(firstPageItem.focusCount, 1);

  await fixture.elements["#atlas-neighborhood-more"].dispatch("click");
  const continuationItem = findDescendant(
    fixture.elements["#relationship-list"],
    (element) => element.dataset.edgeId === directedEdge().edge_id,
  );
  const priorItemAfterContinuation = findDescendant(
    fixture.elements["#relationship-list"],
    (element) => element.dataset.edgeId === actedEdge().edge_id,
  );
  assert.equal(continuationItem.tabIndex, -1);
  assert.equal(continuationItem.focusCount, 1);
  assert.equal(priorItemAfterContinuation.focusCount, 0);

  await fixture.elements["#atlas-neighborhood-more"].dispatch("click");
  const relationshipItems = fixture.elements["#relationship-list"].children.filter(
    (element) => element.className === "relationship-item",
  );
  assert.equal(relationshipItems.length, 2);
  assert.equal(relationshipItems.every((element) => element.focusCount === 0), true);
  assert.equal(fixture.elements["#relationship-list"].focusCount, 0);
  atlas.destroy();
});

test("Graph Atlas search generation prevents an earlier same-binding response from winning", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasRootFixture();
  const cytoscape = fakeCytoscapeHarness();
  const deferred = new Map();
  const api = {
    searchGraph({ query }) {
      return new Promise((resolve) => deferred.set(query, resolve));
    },
    async getGraphEntity() {
      assert.fail("stale-search test must not select a candidate");
    },
    async getGraphNeighborhood() {
      assert.fail("stale-search test must not expand a candidate");
    },
  };
  const atlas = mountGraphAtlas(fixture.root, {
    api,
    cytoscapeFactory: cytoscape.factory,
    initialConfig: GRAPH_CONFIG,
  });

  fixture.elements["#atlas-search"].value = "舊搜尋";
  const older = fixture.elements["#atlas-search-form"].dispatch("submit");
  fixture.elements["#atlas-search"].value = "新搜尋";
  const newer = fixture.elements["#atlas-search-form"].dispatch("submit");
  deferred.get("新搜尋")(graphSearchResponse({
    cursor: "new-search-cursor",
    items: [{
      entity: graphMovie(ORIGIN_ID, "新結果"),
      match_kind: "prefix",
      matched_aliases: [],
      simplified_collision: false,
    }],
  }));
  await newer;
  assert.equal(fixture.elements["#atlas-search-more"].hidden, false);

  fixture.elements["#atlas-search"].value = "第三搜尋";
  const newest = fixture.elements["#atlas-search-form"].dispatch("submit");
  assert.equal(fixture.elements["#atlas-search-more"].hidden, true);
  deferred.get("第三搜尋")(graphSearchResponse({
    items: [{
      entity: graphMovie(ORIGIN_ID, "新結果"),
      match_kind: "prefix",
      matched_aliases: [],
      simplified_collision: false,
    }],
  }));
  await newest;
  deferred.get("舊搜尋")(graphSearchResponse({
    items: [{
      entity: graphMovie(ORIGIN_ID, "舊結果"),
      match_kind: "prefix",
      matched_aliases: [],
      simplified_collision: false,
    }],
  }));
  await older;

  assert.equal(
    findDescendant(
      fixture.elements["#atlas-search-results"],
      (element) => element.textContent === "新結果",
    ) !== null,
    true,
  );
  assert.equal(
    findDescendant(
      fixture.elements["#atlas-search-results"],
      (element) => element.textContent === "舊結果",
    ),
    null,
  );
  atlas.destroy();
});

test("a replacement query detaches prior candidates before its failure resolves", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasRootFixture();
  let rejectReplacement;
  const api = {
    async searchGraph({ query }) {
      if (query === "查詢 A") return graphSearchResponse();
      return new Promise((resolve, reject) => {
        rejectReplacement = reject;
      });
    },
    async getGraphEntity() {
      assert.fail("a failed replacement query must not select the prior candidate");
    },
    async getGraphNeighborhood() {
      assert.fail("a failed replacement query must not expand the prior candidate");
    },
  };
  const atlas = mountGraphAtlas(fixture.root, {
    api,
    cytoscapeFactory: fakeCytoscapeHarness().factory,
    initialConfig: GRAPH_CONFIG,
  });
  fixture.elements["#atlas-search"].value = "查詢 A";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const priorCandidate = findDescendant(
    fixture.elements["#atlas-search-results"],
    (element) => element.dataset.entityId === ORIGIN_ID,
  );
  assert.notEqual(priorCandidate, null);

  fixture.elements["#atlas-search"].value = "查詢 B";
  const replacement = fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidatesDuringRequest = fixture.elements["#atlas-search-results"].children.length;
  const priorListenerDuringRequest = priorCandidate.listeners.has("click");
  const validationError = new Error("invalid user query");
  validationError.status = 422;
  rejectReplacement(validationError);
  await replacement;

  assert.equal(candidatesDuringRequest, 0);
  assert.equal(priorListenerDuringRequest, false);
  assert.equal(fixture.elements["#atlas-search-results"].children.length, 0);
  assert.equal(priorCandidate.listeners.has("click"), false);
  atlas.destroy();
});

test("filter invalidation restores an in-flight search continuation control", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasRootFixture();
  let finishContinuation;
  let continuationCriteria;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph(criteria) {
        if (criteria.cursor === null) return graphSearchResponse({ cursor: "search-next" });
        continuationCriteria = structuredClone(criteria);
        return new Promise((resolve) => { finishContinuation = resolve; });
      },
      async getGraphEntity() {},
      async getGraphNeighborhood() {},
    },
    cytoscapeFactory: fakeCytoscapeHarness().factory,
    initialConfig: GRAPH_CONFIG,
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const continuation = fixture.elements["#atlas-search-more"].dispatch("click");
  assert.equal(fixture.elements["#atlas-search-more"].disabled, true);
  assert.equal(fixture.elements["#atlas-search-status"].textContent, "正在搜尋受控圖譜…");

  fixture.filters[0].checked = false;
  await fixture.filters[0].dispatch("change");

  assert.equal(fixture.elements["#atlas-search-status"].textContent, "");
  assert.equal(fixture.elements["#atlas-search-more"].disabled, false);
  assert.equal(fixture.elements["#atlas-search-more"].hidden, false);
  assert.equal(continuationCriteria.cursor, "search-next");
  finishContinuation(graphSearchResponse({ items: [] }));
  await continuation;
  assert.equal(fixture.elements["#atlas-search-results"].children.length, 1);
  assert.equal(fixture.elements["#atlas-search-more"].hidden, false);
  atlas.destroy();
});

test("filter invalidation restores an in-flight neighborhood continuation control", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasRootFixture();
  let finishContinuation;
  let continuationBody;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() {
        return graphSearchResponse();
      },
      async getGraphEntity() {
        return { ...GRAPH_API_BINDING, entity: graphMovie() };
      },
      async getGraphNeighborhood(body) {
        if (body.cursor === null) {
          return graphNeighborhoodResponse(body, {
            cursor: "neighbor-next",
            groups: [{ entity: graphPerson(), edges: [actedEdge()] }],
          });
        }
        continuationBody = structuredClone(body);
        return new Promise((resolve) => { finishContinuation = resolve; });
      },
    },
    cytoscapeFactory: fakeCytoscapeHarness().factory,
    initialConfig: GRAPH_CONFIG,
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = findDescendant(
    fixture.elements["#atlas-search-results"],
    (element) => element.dataset.entityId === ORIGIN_ID,
  );
  await candidate.dispatch("click");
  const continuation = fixture.elements["#atlas-neighborhood-more"].dispatch("click");
  assert.equal(fixture.elements["#atlas-neighborhood-more"].disabled, true);

  fixture.filters[0].checked = false;
  await fixture.filters[0].dispatch("change");

  assert.equal(fixture.elements["#atlas-neighborhood-more"].disabled, false);
  assert.equal(fixture.elements["#atlas-neighborhood-more"].hidden, true);
  assert.equal(continuationBody.cursor, "neighbor-next");
  finishContinuation(graphNeighborhoodResponse(continuationBody));
  await continuation;
  assert.equal(fixture.elements["#atlas-neighborhood-more"].hidden, true);
  atlas.destroy();
});

test("Graph Atlas failed search replaces its loading status with controlled copy", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasRootFixture();
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() {
        const error = new Error("provider internals");
        error.status = 503;
        throw error;
      },
      async getGraphEntity() {},
      async getGraphNeighborhood() {},
    },
    cytoscapeFactory: fakeCytoscapeHarness().factory,
    initialConfig: GRAPH_CONFIG,
  });
  fixture.elements["#atlas-search"].value = "醉拳";

  await fixture.elements["#atlas-search-form"].dispatch("submit");

  assert.equal(
    fixture.elements["#atlas-search-status"].textContent,
    "搜尋暫時無法完成，請稍後再試。",
  );
  assert.equal(
    fixture.elements["#atlas-search-status"].textContent.includes("provider internals"),
    false,
  );
  atlas.destroy();
});

test("Graph Atlas preserves predicate filters when a later candidate becomes the origin", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasRootFixture();
  const neighborhoodBodies = [];
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() {
        return graphSearchResponse();
      },
      async getGraphEntity() {
        return { ...GRAPH_API_BINDING, entity: graphMovie() };
      },
      async getGraphNeighborhood(body) {
        neighborhoodBodies.push(structuredClone(body));
        return graphNeighborhoodResponse(body);
      },
    },
    cytoscapeFactory: fakeCytoscapeHarness().factory,
    initialConfig: GRAPH_CONFIG,
  });
  const actedFilter = fixture.filters.find(
    (input) => input.dataset.predicateFilter === "ACTED_IN",
  );
  actedFilter.checked = false;
  await actedFilter.dispatch("change");
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = findDescendant(
    fixture.elements["#atlas-search-results"],
    (element) => element.dataset.entityId === ORIGIN_ID,
  );
  await candidate.dispatch("click");

  assert.deepEqual(neighborhoodBodies[0].predicates, [
    "DIRECTED_BY",
    "HAS_GENRE",
    "WRITTEN_BY",
  ]);
  atlas.destroy();
});

test("Graph Atlas filter actions invalidate an earlier in-flight search", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasRootFixture();
  let resolveSearch;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      searchGraph() {
        return new Promise((resolve) => { resolveSearch = resolve; });
      },
      async getGraphEntity() {},
      async getGraphNeighborhood() {},
    },
    cytoscapeFactory: fakeCytoscapeHarness().factory,
    initialConfig: GRAPH_CONFIG,
  });
  fixture.elements["#atlas-search"].value = "舊搜尋";
  const pending = fixture.elements["#atlas-search-form"].dispatch("submit");
  fixture.filters[0].checked = false;
  await fixture.filters[0].dispatch("change");
  resolveSearch(graphSearchResponse());
  await pending;

  assert.equal(fixture.elements["#atlas-search-results"].children.length, 0);
  atlas.destroy();
});

test("Graph Atlas rejects a malformed continuation and requires a verified fresh retry", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasRootFixture();
  let continuationCalls = 0;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ cursor }) {
        if (cursor === null) return graphSearchResponse({ cursor: "next-page" });
        continuationCalls += 1;
        if (continuationCalls === 1) {
          const stale = graphMovie(ORIGIN_ID, "不應出現");
          stale.projection_digest = "9".repeat(64);
          return graphSearchResponse({
            cursor: "next-page",
            items: [
              {
                entity: graphPerson("不應洩漏"),
                match_kind: "prefix",
                matched_aliases: [],
                simplified_collision: false,
              },
              {
                entity: stale,
                match_kind: "prefix",
                matched_aliases: [],
                simplified_collision: false,
              },
            ],
          });
        }
        return graphSearchResponse({ items: [] });
      },
      async getGraphEntity() {},
      async getGraphNeighborhood() {},
    },
    cytoscapeFactory: fakeCytoscapeHarness().factory,
    initialConfig: GRAPH_CONFIG,
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  await fixture.elements["#atlas-search-more"].dispatch("click");

  assert.equal(
    findDescendant(
      fixture.elements["#atlas-search-results"],
      (element) => element.textContent === "不應洩漏",
    ),
    null,
  );
  assert.equal(
    findDescendant(
      fixture.elements["#atlas-search-results"],
      (element) => element.textContent === "醉拳",
    ),
    null,
  );
  assert.equal(fixture.elements["#atlas-release-status"].textContent, "");
  assert.equal(fixture.elements["#atlas-search-more"].hidden, true);

  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  assert.equal(
    findDescendant(
      fixture.elements["#atlas-search-results"],
      (element) => element.textContent === "醉拳",
    ) !== null,
    true,
  );
  assert.equal(fixture.elements["#atlas-release-status"].textContent, "v1.2-demo · v1.2-kg1");
  assert.equal(continuationCalls, 1);
  atlas.destroy();
});

test("Graph Atlas fails closed when its enabled config lacks an exact binding", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasRootFixture();
  const cytoscape = fakeCytoscapeHarness();
  assert.throws(
    () => mountGraphAtlas(fixture.root, {
      api: {},
      cytoscapeFactory: cytoscape.factory,
      initialConfig: { graph_enabled: true, graph_projection_id: "v1.2-kg1" },
    }),
    /binding/i,
  );
  assert.equal(cytoscape.calls.options, null);
});

function bootstrapDocumentFixture() {
  const chat = chatRootFixture();
  const atlas = atlasRootFixture();
  const accessPanel = new FakeElement("section");
  const accessForm = new FakeElement("form");
  const accessCode = new FakeElement("input");
  const accessError = new FakeElement("p");
  const logoutButton = new FakeElement("button");
  chat.root.hidden = true;
  atlas.root.hidden = true;
  const top = {
    "#access-panel": accessPanel,
    "#access-form": accessForm,
    "#access-code": accessCode,
    "#access-error": accessError,
    "#chat-panel": chat.root,
    "#graph-panel": atlas.root,
    "#logout-button": logoutButton,
  };
  const document = {
    defaultView: atlas.root.ownerDocument.defaultView,
    createElement(tagName) {
      const element = new FakeElement(tagName);
      element.ownerDocument = document;
      return element;
    },
    querySelector(selector) {
      return top[selector]
        ?? chat.elements[selector]
        ?? atlas.elements[selector]
        ?? null;
    },
  };
  chat.root.ownerDocument = document;
  atlas.root.ownerDocument = document;
  for (const element of [
    ...Object.values(top),
    ...Object.values(chat.elements),
    ...Object.values(atlas.elements),
    ...atlas.filters,
  ]) {
    element.ownerDocument = document;
  }
  return { document, top, chat, atlas };
}

test("bootstrapApp selects chat or Graph Atlas strictly from the authenticated feature flag", async () => {
  const { bootstrapApp } = await import("../src/hk_movie_rag/static/app.js?bootstrap-contract");

  const chatFixture = bootstrapDocumentFixture();
  const chatApp = await bootstrapApp({
    document: chatFixture.document,
    fetchImpl: async (path) => {
      assert.equal(path, "/api/config");
      return webResponse(200, JSON.stringify({
        graph_enabled: false,
        counts: { movies: 4658, movie_documents: 2 },
        embedding_dimension: 768,
      }));
    },
    cytoscapeFactory: fakeCytoscapeHarness().factory,
  });
  assert.equal(chatFixture.top["#access-panel"].hidden, true);
  assert.equal(chatFixture.chat.root.hidden, false);
  assert.equal(chatFixture.atlas.root.hidden, true);
  assert.equal(chatFixture.chat.elements["#question"].focusCount, 1);
  chatApp.destroy();

  const atlasFixture = bootstrapDocumentFixture();
  const graphCy = fakeCytoscapeHarness();
  const graphApp = await bootstrapApp({
    document: atlasFixture.document,
    fetchImpl: async (path) => {
      assert.equal(path, "/api/config");
      return webResponse(200, JSON.stringify(GRAPH_CONFIG));
    },
    cytoscapeFactory: graphCy.factory,
  });
  assert.equal(atlasFixture.top["#access-panel"].hidden, true);
  assert.equal(atlasFixture.chat.root.hidden, true);
  assert.equal(atlasFixture.atlas.root.hidden, false);
  assert.equal(atlasFixture.atlas.elements["#atlas-release-status"].textContent, "v1.2-demo · v1.2-kg1");
  graphApp.destroy();
  assert.equal(graphCy.calls.destroy, 1);
});

test("Graph Atlas logout and login remount clears prior candidate UI", async () => {
  const app = await boot({
    initialResponder: async (path) => {
      assert.equal(path, "/api/config");
      return response(200, GRAPH_CONFIG);
    },
  });
  app.respondWith(async (path) => {
    assert.match(path, /^\/api\/graph\/search\?/);
    return response(200, graphSearchResponse());
  });
  app.elements["#atlas-search"].value = "醉拳";
  await app.elements["#atlas-search-form"].dispatch("submit");
  assert.equal(app.elements["#atlas-search-results"].children.length, 1);

  app.respondWith(async (path, options) => {
    assert.equal(path, "/api/session");
    assert.equal(options.method, "DELETE");
    return response(204);
  });
  await app.elements["#logout-button"].dispatch("click");
  app.elements["#access-code"].value = "governed-demo";
  app.respondWith(async (path) => {
    if (path === "/api/session") return response(204);
    assert.equal(path, "/api/config");
    return response(200, GRAPH_CONFIG);
  });
  await app.elements["#access-form"].dispatch("submit");

  assert.equal(app.elements["#atlas-search"].value, "");
  assert.equal(app.elements["#atlas-search-status"].textContent, "");
  assert.equal(app.elements["#atlas-search-results"].children.length, 0);
  assert.equal(app.elements["#atlas-search-more"].hidden, true);
});

test("bootstrapApp never falls back to chat when enabled graph binding is malformed", async () => {
  const { bootstrapApp } = await import("../src/hk_movie_rag/static/app.js?fail-closed-contract");
  const fixture = bootstrapDocumentFixture();
  const app = await bootstrapApp({
    document: fixture.document,
    fetchImpl: async () => webResponse(200, JSON.stringify({
      graph_enabled: true,
      graph_projection_id: "v1.2-kg1",
      rag_release_id: "v1.2-demo",
    })),
    cytoscapeFactory: fakeCytoscapeHarness().factory,
  });
  assert.equal(fixture.chat.root.hidden, true);
  assert.equal(fixture.atlas.root.hidden, false);
  assert.equal(fixture.atlas.elements["#atlas-app-error"].textContent.length > 0, true);
  app.destroy();
});

test("bootstrapApp requires a literal graph feature flag before choosing either home", async () => {
  const fixture = bootstrapDocumentFixture();
  const app = await bootstrapApp({
    document: fixture.document,
    fetchImpl: async () => webResponse(200, JSON.stringify({
      graph_enabled: "false",
      counts: { movies: 4658, movie_documents: 2 },
      embedding_dimension: 768,
    })),
    cytoscapeFactory: fakeCytoscapeHarness().factory,
  });
  assert.equal(fixture.chat.root.hidden, true);
  assert.equal(fixture.atlas.root.hidden, false);
  assert.equal(fixture.atlas.elements["#atlas-app-error"].textContent.length > 0, true);
  app.destroy();
});

function htmlTagById(id) {
  const escaped = id.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = indexHtml.match(new RegExp(`<([a-z][a-z0-9-]*)\\b([^>]*\\bid=["']${escaped}["'][^>]*)>`, "i"));
  assert.notEqual(match, null, `missing #${id}`);
  return { tagName: match[1].toLowerCase(), attributes: match[2] };
}

test("served markup exposes the semantic Graph Atlas workspace without hiding its equivalent list", () => {
  const graphPanel = htmlTagById("graph-panel");
  const graphCanvas = htmlTagById("graph-canvas");
  const relationshipList = htmlTagById("relationship-list");
  const inspector = htmlTagById("atlas-inspector");
  const inspectorSheet = htmlTagById("atlas-inspector-sheet");
  const inspectorOpen = htmlTagById("atlas-inspector-open");
  const inspectorClose = htmlTagById("atlas-inspector-close");
  const breadcrumb = htmlTagById("atlas-breadcrumb");
  const explanation = htmlTagById("atlas-explanation");

  assert.equal(graphPanel.tagName, "section");
  assert.equal(graphCanvas.tagName, "div");
  assert.equal(relationshipList.tagName, "section");
  assert.match(graphCanvas.attributes, /\baria-describedby=["']graph-canvas-description["']/i);
  assert.match(relationshipList.attributes, /\brole=["']list["']/i);
  assert.equal(inspector.tagName, "aside");
  assert.equal(inspectorSheet.tagName, "div");
  assert.equal(inspectorOpen.tagName, "button");
  assert.equal(inspectorClose.tagName, "button");
  assert.match(inspectorOpen.attributes, /\baria-expanded=["']false["']/i);
  assert.equal(breadcrumb.tagName, "ol");
  assert.equal(explanation.tagName, "div");
  assert.equal(/\bhidden\b/i.test(relationshipList.attributes), false);
  assert.equal(/\baria-hidden\b/i.test(relationshipList.attributes), false);
  assert.match(indexHtml, /<script\b[^>]*\bsrc=["']\/static\/app\.js["'][^>]*\btype=["']module["'][^>]*>/i);
  assert.equal(/<(?:svg|img)\b/i.test(indexHtml), false);
  assert.equal(/(?:src|href)=["']https?:\/\//i.test(indexHtml), false);
  assert.match(
    indexHtml,
    /<a\b[^>]*\bclass=["'][^"']*graph-list-link[^"']*["'][^>]*\bhref=["']#relationship-list["'][^>]*>/i,
  );
  for (const unsafeRenderer of ["innerHTML", "insertAdjacentHTML", "DOMParser"]) {
    assert.equal(explanationSource.includes(unsafeRenderer), false);
  }
});

test("Graph Atlas styles encode the approved desktop hierarchy and mobile list-first fallback", () => {
  for (const token of [
    "--atlas-bg: #0d1111",
    "--atlas-ivory: #f6f0e5",
    "--atlas-coral: #ef5b3f",
    "--atlas-coral-bright: #ff795e",
    "--atlas-jade: #84b89b",
  ]) {
    assert.equal(stylesSource.includes(token), true, `missing ${token}`);
  }
  assert.match(stylesSource, /\.atlas-workspace\s*\{[^}]*grid-template-areas:/s);
  assert.match(stylesSource, /@media\s*\(max-width:\s*767px\)/);
  assert.match(stylesSource, /@media\s*\(max-width:\s*1023px\)\s*and\s*\(min-width:\s*768px\)/);
  assert.match(stylesSource, /@media\s*\(prefers-reduced-motion:\s*reduce\)/);
  assert.match(stylesSource, /@media\s*\(max-width:\s*767px\)[\s\S]*\.relationship-list\s*\{[^}]*position:\s*static/s);
  assert.match(stylesSource, /@media\s*\(max-width:\s*767px\)[\s\S]*\.graph-canvas-description\s*\{[^}]*position:\s*static/s);
  assert.match(stylesSource, /\.atlas-product\s+button,[\s\S]*min-height:\s*44px/s);
  const anchorTargetRule = stylesSource.match(/\.atlas-product\s+a\s*\{([^}]*)\}/s);
  assert.notEqual(anchorTargetRule, null);
  assert.match(anchorTargetRule[1], /min-height:\s*44px/);
  assert.match(anchorTargetRule[1], /min-width:\s*44px/);
  assert.match(stylesSource, /safe-area-inset-bottom/);
  assert.match(stylesSource, /html,\s*body\s*\{[^}]*overflow-x:\s*hidden/s);
  assert.match(stylesSource, /\.atlas-inspector-sheet\.is-open\s*\{/);
  assert.match(stylesSource, /#atlas-path-status\s*\{/);
  assert.match(stylesSource, /\.relationship-inspect\s*\{/);
  assert.match(stylesSource, /\.relationship-item:focus-visible\s*\{/);
  const desktopListRule = stylesSource.match(/\.relationship-list\s*\{([^}]*)\}/s);
  assert.notEqual(desktopListRule, null);
  assert.equal(/display:\s*none|visibility:\s*hidden/i.test(desktopListRule[1]), false);
});

test("mobile expansion controls avoid grid stretching and masthead logout keeps a 44px target", () => {
  const mobileStart = stylesSource.indexOf("@media (max-width: 767px)");
  const mobileEnd = stylesSource.indexOf("@media", mobileStart + 1);
  assert.notEqual(mobileStart, -1);
  assert.notEqual(mobileEnd, -1);
  const mobileStyles = stylesSource.slice(mobileStart, mobileEnd);
  assert.match(
    mobileStyles,
    /\.atlas-expansion-controls\s*\{[^}]*align-self:\s*start/s,
  );
  assert.match(stylesSource, /#logout-button\s*\{[^}]*min-height:\s*44px/s);
});

test("mobile collision candidates stay bounded in main and path choosers", () => {
  const mobileStart = stylesSource.indexOf("@media (max-width: 767px)");
  const mobileEnd = stylesSource.indexOf("@media", mobileStart + 1);
  assert.notEqual(mobileStart, -1);
  assert.notEqual(mobileEnd, -1);
  const mobileStyles = stylesSource.slice(mobileStart, mobileEnd);
  const mainCandidateRule = mobileStyles.match(/\.search-candidate\s*\{([^}]*)\}/s);
  assert.notEqual(mainCandidateRule, null);
  assert.match(mainCandidateRule[1], /min-width:\s*0/);
  assert.match(mainCandidateRule[1], /max-width:\s*100%/);
  assert.match(
    mobileStyles,
    /\.search-candidate\s+button,\s*\.path-endpoint-candidate\s*\{[^}]*max-width:\s*100%[^}]*white-space:\s*normal[^}]*overflow-wrap:\s*anywhere/s,
  );
  assert.match(
    stylesSource,
    /\.path-endpoint-candidate\s*\{[^}]*width:\s*100%[^}]*overflow-wrap:\s*anywhere/s,
  );
});

test("Graph Atlas desktop relationship overlay keeps semantic actions pointer reachable", () => {
  const focusedRelationshipListRule = stylesSource.match(
    /\.relationship-list:focus,\s*\.relationship-list:focus-within\s*\{([^}]*)\}/s,
  );
  assert.notEqual(focusedRelationshipListRule, null);
  assert.match(focusedRelationshipListRule[1], /height:\s*calc\(100%\s*-\s*2rem\)/);
  assert.match(focusedRelationshipListRule[1], /overflow:\s*auto/);
  assert.doesNotMatch(focusedRelationshipListRule[1], /320px/);
});
