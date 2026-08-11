"use strict";

const MOVIE_ENTITY_PATTERN = /^movie:([A-Za-z0-9._~-]+)$/;
const PERSON_ENTITY_PATTERN = /^person-name:[0-9a-f]{64}$/;
const GENRE_ENTITY_PATTERN = /^genre:(?:[A-Za-z0-9._~-]|%[0-9A-F]{2})+$/;
const PATH_LIKE_SEPARATOR_PATTERN = /[\/\\\uFF0F\uFF3C\u2215\u2044\u29F5]/u;
const MOVIE_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/;
const ENTITY_TYPES = new Set(["movie", "person", "genre"]);

export class ApiError extends Error {
  constructor(status, code = "request_failed", requestId = null) {
    super("The governed API request could not be completed.");
    this.name = "ApiError";
    this.status = Number.isInteger(status) ? status : 0;
    this.code = code;
    this.requestId = requestId;
  }
}

function canonicalEntityId(value) {
  if (
    typeof value !== "string"
    || value.length === 0
    || new TextEncoder().encode(value).length > 256
  ) {
    throw new TypeError("A canonical entity ID is required.");
  }
  const movieMatch = MOVIE_ENTITY_PATTERN.exec(value);
  if (movieMatch && movieMatch[1] !== "." && movieMatch[1] !== "..") return value;
  if (PERSON_ENTITY_PATTERN.test(value)) return value;
  if (GENRE_ENTITY_PATTERN.test(value)) {
    const suffix = value.slice("genre:".length);
    try {
      const decoded = decodeURIComponent(suffix);
      const normalized = decoded.normalize("NFC").trim();
      const encoded = encodeURIComponent(normalized)
        .replace(/[!'()*]/g, (character) => `%${character.charCodeAt(0).toString(16).toUpperCase()}`);
      if (
        normalized
        && normalized !== "."
        && normalized !== ".."
        && !PATH_LIKE_SEPARATOR_PATTERN.test(normalized)
        && encoded === suffix
      ) return value;
    } catch {
      // Rejected below with a fixed public error.
    }
  }
  throw new TypeError("A canonical entity ID is required.");
}

function movieId(value) {
  if (typeof value !== "string" || !MOVIE_ID_PATTERN.test(value)) {
    throw new TypeError("A governed movie ID is required.");
  }
  return value;
}

function safeRequestId(payload) {
  const candidates = [payload?.request_id, payload?.detail?.request_id];
  return candidates.find(
    (value) => typeof value === "string" && /^[A-Za-z0-9_-]{1,128}$/.test(value),
  ) || null;
}

async function parseJsonResponse(response) {
  const status = Number.isInteger(response?.status) ? response.status : 0;
  if (status === 204) return null;

  let text;
  try {
    text = await response.text();
  } catch {
    throw new ApiError(status, "invalid_response");
  }
  let payload;
  try {
    payload = JSON.parse(text);
  } catch {
    throw new ApiError(status, "invalid_response");
  }
  if (payload === null || typeof payload !== "object" || Array.isArray(payload)) {
    throw new ApiError(status, "invalid_response");
  }
  if (!response.ok) {
    throw new ApiError(status, "request_failed", safeRequestId(payload));
  }
  return payload;
}

function jsonOptions(method, body, signal) {
  const options = {
    method,
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  if (signal !== undefined) options.signal = signal;
  return options;
}

function plainOptions(method, signal) {
  const options = { method, credentials: "same-origin" };
  if (signal !== undefined) options.signal = signal;
  return options;
}

export function createApiClient(fetchImpl) {
  if (typeof fetchImpl !== "function") {
    throw new TypeError("A fetch implementation is required.");
  }

  async function request(path, options) {
    try {
      return await parseJsonResponse(await fetchImpl(path, options));
    } catch (error) {
      if (error instanceof ApiError) throw error;
      throw new ApiError(0, "network_error");
    }
  }

  function get(path, signal) {
    return request(path, plainOptions("GET", signal));
  }

  function post(path, body, signal) {
    return request(path, jsonOptions("POST", body, signal));
  }

  return Object.freeze({
    async getConfig({ signal } = {}) {
      return get("/api/config", signal);
    },

    async createSession(accessCode, { signal } = {}) {
      return post("/api/session", { access_code: String(accessCode) }, signal);
    },

    async deleteSession({ signal } = {}) {
      return request("/api/session", plainOptions("DELETE", signal));
    },

    async chat(question, history, { signal } = {}) {
      return post("/api/chat", { question, history }, signal);
    },

    posterPath(value) {
      return `/api/posters/${movieId(value)}`;
    },

    async searchGraph(
      { query, entityTypes = [], limit = 20, cursor = null },
      { signal } = {},
    ) {
      const normalizedQuery = typeof query === "string" ? query.trim() : "";
      if (!normalizedQuery || normalizedQuery.length > 128) {
        throw new TypeError("A graph search query is required.");
      }
      if (
        !Array.isArray(entityTypes)
        || entityTypes.some((value) => !ENTITY_TYPES.has(value))
        || new Set(entityTypes).size !== entityTypes.length
      ) {
        throw new TypeError("Graph entity types are invalid.");
      }
      if (!Number.isInteger(limit) || limit < 1 || limit > 20) {
        throw new TypeError("Graph search limit is invalid.");
      }
      if (cursor !== null && typeof cursor !== "string") {
        throw new TypeError("Graph search cursor is invalid.");
      }
      const queryParams = new URLSearchParams();
      queryParams.set("q", normalizedQuery);
      for (const entityType of entityTypes) {
        queryParams.append("entity_type", entityType);
      }
      queryParams.set("limit", String(limit));
      if (cursor !== null) queryParams.set("cursor", cursor);
      return get(`/api/graph/search?${queryParams.toString()}`, signal);
    },

    async getGraphEntity(entityId, { signal } = {}) {
      return get(`/api/graph/entities/${canonicalEntityId(entityId)}`, signal);
    },

    async getGraphNeighborhood(body, { signal } = {}) {
      return post("/api/graph/neighborhood", body, signal);
    },

    async getGraphPaths(body, { signal } = {}) {
      return post("/api/graph/paths", body, signal);
    },

    async getGraphRecommendations(body, { signal } = {}) {
      return post("/api/graph/recommendations", body, signal);
    },

    async explainGraph(body, { signal } = {}) {
      return post("/api/graph/explain", body, signal);
    },
  });
}
