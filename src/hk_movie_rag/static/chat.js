"use strict";

const POSTER_RETRY_DELAYS_MS = Object.freeze([200, 500]);
const MOVIE_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/;

function paragraph(document, text, className = "") {
  const element = document.createElement("p");
  element.textContent = text;
  if (className) element.className = className;
  return element;
}

function posterState(document, text, label) {
  const unavailable = document.createElement("div");
  unavailable.className = "poster-unavailable";
  unavailable.setAttribute("role", "status");
  unavailable.setAttribute("aria-label", label);
  unavailable.textContent = text;
  return unavailable;
}

function movieIds(movies) {
  if (!Array.isArray(movies)) return [];
  return movies
    .map((movie) => movie?.movie_id)
    .filter((value) => typeof value === "string" && MOVIE_ID_PATTERN.test(value))
    .slice(0, 8);
}

function governedPosterPath(movie, api) {
  if (typeof movie?.poster_url !== "string") return null;
  try {
    const expected = api.posterPath(movie.movie_id);
    return movie.poster_url === expected ? expected : null;
  } catch {
    return null;
  }
}

function renderMovie(document, movie, api, setTimer) {
  const card = document.createElement("article");
  card.className = "movie-card";
  const posterPath = governedPosterPath(movie, api);
  if (posterPath !== null) {
    const image = document.createElement("img");
    image.src = posterPath;
    image.alt = `${movie.chinese_title || movie.movie_id} 海報（受限演示）`;
    image.loading = "lazy";
    let retryCount = 0;
    let retryScheduled = false;
    let finalized = false;
    let loaded = false;
    image.addEventListener("load", () => {
      loaded = true;
      retryScheduled = false;
    });
    image.addEventListener("error", () => {
      if (loaded || finalized || retryScheduled) return;
      if (retryCount < POSTER_RETRY_DELAYS_MS.length) {
        const delay = POSTER_RETRY_DELAYS_MS[retryCount];
        retryCount += 1;
        retryScheduled = true;
        setTimer(() => {
          retryScheduled = false;
          if (loaded || finalized) return;
          image.src = posterPath;
        }, delay);
        return;
      }
      finalized = true;
      const title = movie.chinese_title || movie.english_title || movie.movie_id;
      image.replaceWith(
        posterState(document, "海報暫時無法載入", `${title}海報暫時無法載入`),
      );
    });
    card.append(image);
  } else {
    card.append(posterState(document, "暂无海报", "暂无海报"));
  }

  const details = document.createElement("div");
  const heading = document.createElement("h3");
  heading.textContent = movie.chinese_title || movie.english_title || movie.movie_id;
  details.append(heading);
  if (movie.english_title) {
    details.append(paragraph(document, movie.english_title, "english-title"));
  }
  const facets = document.createElement("p");
  facets.className = "movie-facets";
  facets.textContent = `${movie.tier || "?"} 級${movie.pilot_movie === true ? " · 試點片" : ""}`;
  details.append(facets);

  const facts = [
    ["上映", movie.release_date],
    ["導演", movie.director],
    ["演員", movie.cast],
    ["類型", movie.genre],
  ];
  const list = document.createElement("dl");
  for (const [label, value] of facts) {
    if (!value) continue;
    const row = document.createElement("div");
    const term = document.createElement("dt");
    term.textContent = label;
    const description = document.createElement("dd");
    description.textContent = value;
    row.append(term, description);
    list.append(row);
  }
  details.append(list);
  card.append(details);
  return card;
}

function renderCitation(document, citation) {
  const card = document.createElement("article");
  card.className = "citation-card";
  const source = document.createElement("p");
  source.className = "citation-source";
  const page = citation.page_number ? ` · 第 ${citation.page_number} 頁` : " · 結構化資料";
  source.textContent = `${citation.movie_title || citation.movie_id}${page}`;
  const id = document.createElement("code");
  id.textContent = citation.citation_id;
  card.append(source, paragraph(document, citation.excerpt || ""), id);
  return card;
}

function renderAnswer(document, question, answer, api, setTimer) {
  const turn = document.createElement("section");
  turn.className = "conversation-turn";

  const questionCard = document.createElement("section");
  questionCard.className = "question-card";
  questionCard.append(paragraph(document, question));
  turn.append(questionCard);

  const answerCard = document.createElement("article");
  answerCard.className = "answer-card";
  const answerHeading = document.createElement("h3");
  answerHeading.textContent = "回答";
  answerCard.append(answerHeading);
  for (const line of String(answer.answer_markdown || "").split(/\n+/)) {
    const trimmed = line.trim();
    if (trimmed) answerCard.append(paragraph(document, trimmed));
  }
  turn.append(answerCard);

  const movies = Array.isArray(answer.movies) ? answer.movies : [];
  for (const movie of movies) turn.append(renderMovie(document, movie, api, setTimer));

  const citations = Array.isArray(answer.citations) ? answer.citations : [];
  const citationSection = document.createElement("details");
  citationSection.className = "citation-section";
  const citationHeading = document.createElement("summary");
  citationHeading.textContent = `引用（${citations.length}）`;
  citationSection.append(citationHeading);
  for (const citation of citations) {
    citationSection.append(renderCitation(document, citation));
  }
  turn.append(citationSection);
  return turn;
}

export function mountChat(root, {
  api,
  config,
  onUnauthorized = () => {},
  setTimer = globalThis.setTimeout,
} = {}) {
  if (!root || typeof root.querySelector !== "function" || !root.ownerDocument) {
    throw new TypeError("A chat root with an owner document is required.");
  }
  if (!api || typeof api.chat !== "function" || typeof api.posterPath !== "function") {
    throw new TypeError("A chat API client is required.");
  }
  const document = root.ownerDocument;
  const newChatButton = root.querySelector("#new-chat-button");
  const questionForm = root.querySelector("#question-form");
  const questionInput = root.querySelector("#question");
  const askButton = root.querySelector("#ask-button");
  const chatStatus = root.querySelector("#chat-status");
  const chatError = root.querySelector("#chat-error");
  const conversation = root.querySelector("#conversation");
  const releaseSummary = root.querySelector("#release-summary");
  const listeners = [];
  let successfulHistory = [];
  let generation = 0;
  let destroyed = false;

  function listen(element, eventName, listener) {
    element.addEventListener(eventName, listener);
    listeners.push([element, eventName, listener]);
  }

  function setLoading(loading) {
    askButton.disabled = loading;
    questionInput.disabled = loading;
    chatStatus.textContent = loading ? "正在檢索受控資料並驗證引用…" : "";
  }

  function reset() {
    generation += 1;
    successfulHistory = [];
    setLoading(false);
    conversation.replaceChildren(
      paragraph(document, "答案會在這裡顯示，並附上資料庫引用。", "empty-state"),
    );
  }

  function focus() {
    questionInput.focus();
  }

  async function submit(event) {
    event.preventDefault();
    const question = questionInput.value.trim();
    if (!question) {
      chatError.textContent = "請先輸入問題。";
      focus();
      return;
    }
    setLoading(true);
    chatError.textContent = "";
    const requestGeneration = generation;
    try {
      const answer = await api.chat(question, successfulHistory);
      if (destroyed || requestGeneration !== generation) return;
      if (successfulHistory.length === 0) conversation.replaceChildren();
      conversation.append(renderAnswer(document, question, answer, api, setTimer));
      successfulHistory = [
        ...successfulHistory,
        {
          question,
          answer: String(answer.answer_markdown || ""),
          movie_ids: movieIds(answer.movies),
        },
      ].slice(-4);
      questionInput.value = "";
    } catch (error) {
      if (destroyed || requestGeneration !== generation) return;
      if (error?.status === 401) {
        reset();
        onUnauthorized();
      } else if (error?.status === 422) {
        chatError.textContent = "問題格式不正確，請縮短後再試。";
      } else {
        chatError.textContent = "目前無法產生受引用支持的答案，請稍後再試。";
      }
    } finally {
      if (!destroyed && requestGeneration === generation) setLoading(false);
    }
  }

  listen(questionForm, "submit", submit);
  listen(newChatButton, "click", () => {
    chatError.textContent = "";
    questionInput.value = "";
    reset();
    focus();
  });
  for (const button of root.querySelectorAll("[data-question]")) {
    listen(button, "click", () => {
      questionInput.value = button.dataset.question || "";
      focus();
    });
  }

  const counts = config?.counts || {};
  releaseSummary.textContent = `${Number(counts.movies || 0).toLocaleString()} 部電影 · ${Number(counts.movie_documents || 0)} 份深度文檔 · ${Number(config?.embedding_dimension || 0)}D`;
  reset();
  focus();

  return Object.freeze({
    focus,
    reset,
    destroy() {
      if (destroyed) return;
      destroyed = true;
      generation += 1;
      for (const [element, eventName, listener] of listeners) {
        element.removeEventListener(eventName, listener);
      }
      listeners.length = 0;
      setLoading(false);
    },
  });
}
