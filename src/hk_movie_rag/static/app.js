"use strict";

const accessPanel = document.querySelector("#access-panel");
const accessForm = document.querySelector("#access-form");
const accessCode = document.querySelector("#access-code");
const accessError = document.querySelector("#access-error");
const chatPanel = document.querySelector("#chat-panel");
const logoutButton = document.querySelector("#logout-button");
const questionForm = document.querySelector("#question-form");
const questionInput = document.querySelector("#question");
const askButton = document.querySelector("#ask-button");
const chatStatus = document.querySelector("#chat-status");
const chatError = document.querySelector("#chat-error");
const conversation = document.querySelector("#conversation");
const releaseSummary = document.querySelector("#release-summary");

function showAuthenticated(authenticated) {
  accessPanel.hidden = authenticated;
  chatPanel.hidden = !authenticated;
  logoutButton.hidden = !authenticated;
  if (authenticated) {
    questionInput.focus();
  } else {
    accessCode.focus();
  }
}

async function requestJson(path, options = {}) {
  const response = await fetch(path, {
    credentials: "same-origin",
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
  });
  if (!response.ok) {
    const error = new Error(`request failed: ${response.status}`);
    error.status = response.status;
    throw error;
  }
  if (response.status === 204) {
    return null;
  }
  return response.json();
}

async function loadConfig() {
  const config = await requestJson("/api/config");
  const counts = config.counts;
  releaseSummary.textContent = `${counts.movies.toLocaleString()} 部電影 · ${counts.movie_documents} 份深度文檔 · ${config.embedding_dimension}D`;
  return config;
}

accessForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  accessError.textContent = "";
  const submittedCode = accessCode.value;
  try {
    await requestJson("/api/session", {
      method: "POST",
      body: JSON.stringify({ access_code: submittedCode }),
    });
    accessCode.value = "";
    await loadConfig();
    showAuthenticated(true);
  } catch (error) {
    accessCode.value = "";
    accessError.textContent = error.status === 401 ? "演示碼不正確。" : "暫時無法登入，請稍後再試。";
    accessCode.focus();
  }
});

logoutButton.addEventListener("click", async () => {
  logoutButton.disabled = true;
  chatError.textContent = "";
  try {
    await requestJson("/api/session", { method: "DELETE" });
    conversation.replaceChildren(paragraph("答案會在這裡顯示，並附上資料庫引用。", "empty-state"));
    releaseSummary.textContent = "";
    showAuthenticated(false);
  } catch (error) {
    chatError.textContent = "暫時無法登出，請再試一次。";
  } finally {
    logoutButton.disabled = false;
  }
});

document.querySelectorAll("[data-question]").forEach((button) => {
  button.addEventListener("click", () => {
    questionInput.value = button.dataset.question || "";
    questionInput.focus();
  });
});

questionForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const question = questionInput.value.trim();
  if (!question) {
    chatError.textContent = "請先輸入問題。";
    questionInput.focus();
    return;
  }
  setLoading(true);
  chatError.textContent = "";
  try {
    const answer = await requestJson("/api/chat", {
      method: "POST",
      body: JSON.stringify({ question }),
    });
    renderAnswer(question, answer);
    questionInput.value = "";
  } catch (error) {
    if (error.status === 401) {
      showAuthenticated(false);
      accessError.textContent = "工作階段已結束，請重新登入。";
    } else if (error.status === 422) {
      chatError.textContent = "問題格式不正確，請縮短後再試。";
    } else {
      chatError.textContent = "目前無法產生受引用支持的答案，請稍後再試。";
    }
  } finally {
    setLoading(false);
  }
});

function setLoading(loading) {
  askButton.disabled = loading;
  questionInput.disabled = loading;
  chatStatus.textContent = loading ? "正在檢索受控資料並驗證引用…" : "";
}

function renderAnswer(question, answer) {
  const fragment = document.createDocumentFragment();

  const questionCard = document.createElement("section");
  questionCard.className = "question-card";
  questionCard.append(paragraph(question));
  fragment.append(questionCard);

  const answerCard = document.createElement("article");
  answerCard.className = "answer-card";
  const answerHeading = document.createElement("h3");
  answerHeading.textContent = "回答";
  answerCard.append(answerHeading);
  String(answer.answer_markdown || "")
    .split(/\n+/)
    .map((line) => line.trim())
    .filter(Boolean)
    .forEach((line) => answerCard.append(paragraph(line)));
  fragment.append(answerCard);

  const movies = Array.isArray(answer.movies) ? answer.movies : [];
  movies.forEach((movie) => fragment.append(renderMovie(movie)));

  const citations = Array.isArray(answer.citations) ? answer.citations : [];
  const citationSection = document.createElement("section");
  citationSection.className = "citation-section";
  const citationHeading = document.createElement("h3");
  citationHeading.textContent = `引用（${citations.length}）`;
  citationSection.append(citationHeading);
  citations.forEach((citation) => citationSection.append(renderCitation(citation)));
  fragment.append(citationSection);

  conversation.replaceChildren(fragment);
}

function renderMovie(movie) {
  const card = document.createElement("article");
  card.className = "movie-card";
  if (isSameOriginPosterPath(movie.poster_url)) {
    const image = document.createElement("img");
    image.src = movie.poster_url;
    image.alt = `${movie.chinese_title || movie.movie_id} 海報（受限演示）`;
    image.loading = "lazy";
    image.addEventListener("error", () => {
      const unavailable = document.createElement("div");
      const title = movie.chinese_title || movie.english_title || movie.movie_id;
      unavailable.className = "poster-unavailable";
      unavailable.setAttribute("role", "status");
      unavailable.setAttribute("aria-label", `${title}海報暫不可用`);
      unavailable.textContent = "海報暫不可用";
      image.replaceWith(unavailable);
    });
    card.append(image);
  }
  const details = document.createElement("div");
  const heading = document.createElement("h3");
  heading.textContent = movie.chinese_title || movie.english_title || movie.movie_id;
  details.append(heading);
  if (movie.english_title) details.append(paragraph(movie.english_title, "english-title"));
  const facts = [
    ["上映", movie.release_date],
    ["導演", movie.director],
    ["演員", movie.cast],
    ["類型", movie.genre],
  ];
  const list = document.createElement("dl");
  facts.filter(([, value]) => value).forEach(([label, value]) => {
    const row = document.createElement("div");
    const term = document.createElement("dt");
    term.textContent = label;
    const description = document.createElement("dd");
    description.textContent = value;
    row.append(term, description);
    list.append(row);
  });
  details.append(list);
  card.append(details);
  return card;
}

function renderCitation(citation) {
  const card = document.createElement("article");
  card.className = "citation-card";
  const source = document.createElement("p");
  source.className = "citation-source";
  const page = citation.page_number ? ` · 第 ${citation.page_number} 頁` : " · 結構化資料";
  source.textContent = `${citation.movie_title || citation.movie_id}${page}`;
  const id = document.createElement("code");
  id.textContent = citation.citation_id;
  card.append(source, paragraph(citation.excerpt || ""), id);
  return card;
}

function isSameOriginPosterPath(value) {
  return typeof value === "string" && /^\/api\/posters\/[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(value);
}

function paragraph(text, className = "") {
  const element = document.createElement("p");
  element.textContent = text;
  if (className) element.className = className;
  return element;
}

(async () => {
  try {
    await loadConfig();
    showAuthenticated(true);
  } catch (error) {
    showAuthenticated(false);
  }
})();
