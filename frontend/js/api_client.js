const TRAILING_PUNCTUATION = /[。.！!？?\s]+$/u;

export function normalizeScenarioQuery(query) {
  return String(query ?? "").trim().replace(TRAILING_PUNCTUATION, "");
}

function cleanEndpoint(path) {
  return String(path ?? "").replace(/^\/+/, "").replace(/^api\//, "");
}

function buildApiError(body) {
  const error = new Error(typeof body?.detail === "string" ? body.detail : "请求失败，请检查参数后重试。");
  error.steps = body?.thought_steps;
  error.dispatchNotice = body?.status ? body : null;
  error.temporaryFence = body?.temporary_nofly_zone;
  return error;
}

function closePosition(a, b) {
  if (!a || !b) return false;
  return Math.abs(a.lon - b.lon) <= 1e-5
    && Math.abs(a.lat - b.lat) <= 1e-5
    && Math.abs(a.alt - b.alt) <= 0.15;
}

function ownEntry(map, key) {
  return map && typeof map === "object" && Object.hasOwn(map, key) ? map[key] : null;
}

export class ApiClient {
  constructor() {
    this.mode = "online";
    this.apiBase = "api";
    this.layersUrl = "demo-data/layers.json";
    this.scenariosUrl = "demo-data/scenarios.json";
    this.scenesUrl = "demo-data/scenes.json";
    this.sceneId = null;
    this.sceneIndex = null;
    this.scenarios = null;
    this.layersCache = null;
    this.initPromise = null;
    this.segmentKeys = new WeakMap();
    this.activeSegmentKey = null;
  }

  get isOffline() {
    return this.mode === "static_preview";
  }

  init() {
    this.initPromise ??= this.#loadConfig();
    return this.initPromise;
  }

  async #loadConfig() {
    try {
      const response = await fetch("runtime-config.json", { cache: "no-store" });
      if (response.ok) {
        const config = await response.json();
        if (config?.mode === "static_preview") {
          this.mode = "static_preview";
          this.layersUrl = config.layersUrl || this.layersUrl;
          this.scenariosUrl = config.scenariosUrl || this.scenariosUrl;
          this.scenesUrl = config.scenesUrl || this.scenesUrl;
          this.scenarios = await this.#fetchStaticJson(this.scenariosUrl, "离线场景快照");
          return this;
        }
        if (typeof config?.apiBase === "string" && config.apiBase.trim()) {
          this.apiBase = config.apiBase.trim().replace(/^\/+|\/+$/g, "");
        }
      }
    } catch {
      // Missing or unreachable runtime-config.json defaults to online FastAPI mode.
    }
    this.mode = "online";
    return this;
  }

  async #fetchStaticJson(url, label) {
    let response;
    try {
      response = await fetch(url);
    } catch (error) {
      throw new Error(`${label}加载失败，请检查静态资源路径。`, { cause: error });
    }
    if (!response.ok) {
      throw new Error(`${label}加载失败（HTTP ${response.status}）。`);
    }
    return response.json();
  }

  resolveOnlineUrl(path) {
    const endpoint = cleanEndpoint(path);
    const scoped = endpoint === "layers/all" && this.sceneId ? `?scene=${encodeURIComponent(this.sceneId)}` : "";
    return `${this.apiBase}/${endpoint}${scoped}`;
  }

  /** 返回 { default_scene_id, scenes: [...] }；旧版单场景后端或缺少离线索引时返回 null。 */
  async listScenes() {
    await this.init();
    if (this.isOffline) {
      try {
        const response = await fetch(this.scenesUrl);
        this.sceneIndex = response.ok ? await response.json() : null;
      } catch {
        this.sceneIndex = null;
      }
      return this.sceneIndex;
    }
    try {
      const response = await fetch(this.resolveOnlineUrl("scenes"));
      return response.ok ? await response.json() : null;
    } catch {
      return null;
    }
  }

  /** 切换后续请求所属场景；离线模式同时换装该场景的图层与预计算剧本快照。 */
  async setScene(sceneId) {
    await this.init();
    if (this.isOffline) {
      const files = this.sceneIndex?.files ? ownEntry(this.sceneIndex.files, sceneId) : null;
      if (!files) throw new Error(`离线预览未收录场景 ${sceneId}。`);
      const scenarios = files.scenariosUrl === this.scenariosUrl && this.scenarios
        ? this.scenarios : await this.#fetchStaticJson(files.scenariosUrl, "离线场景快照");
      if (files.layersUrl !== this.layersUrl) this.layersCache = null;
      this.layersUrl = files.layersUrl;
      this.scenariosUrl = files.scenariosUrl;
      this.scenarios = scenarios;
    }
    this.segmentKeys = new WeakMap();
    this.activeSegmentKey = null;
    this.sceneId = sceneId;
  }

  activateRoute(routeResult) {
    this.activeSegmentKey = routeResult ? (this.segmentKeys.get(routeResult) ?? null) : null;
  }

  checkpointsFor(routeResult, emergencyType = null) {
    if (!this.isOffline || !routeResult || !this.scenarios?.segments) return [];
    const key = this.segmentKeys.get(routeResult) ?? this.activeSegmentKey;
    const segment = key ? ownEntry(this.scenarios.segments, key) : null;
    if (!segment?.checkpoints?.length) return [];
    if (!emergencyType) return segment.checkpoints;
    return segment.checkpoints.filter((item) => Boolean(ownEntry(item.emergencies, emergencyType)));
  }

  nextCheckpoint(routeResult, emergencyType, elapsedSeconds) {
    const candidates = this.checkpointsFor(routeResult, emergencyType);
    return candidates.find((item) => item.elapsed_s >= elapsedSeconds - 0.08) ?? null;
  }

  async request(path, payload, exchange) {
    await this.init();
    if (this.isOffline) {
      return this.#offlineRequest(cleanEndpoint(path), payload, exchange);
    }
    const url = this.resolveOnlineUrl(path);
    const scoped = payload && this.sceneId && !Object.hasOwn(payload, "scene_id")
      ? { ...payload, scene_id: this.sceneId } : payload;
    const options = scoped === undefined ? {} : {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(scoped),
    };
    let response;
    let raw;
    try {
      response = await fetch(url, options);
      raw = await response.text();
    } catch (error) {
      const detail = response ? "读取回复时连接中断。" : "没有收到调度回复，请检查本机服务。";
      if (response) exchange?.receive(response, detail);
      else exchange?.fail(detail);
      throw new Error(detail, { cause: error });
    }
    let body;
    try {
      body = JSON.parse(raw);
    } catch (error) {
      exchange?.receive(response, raw);
      throw new Error("服务返回了无法解析的响应正文。", { cause: error });
    }
    exchange?.receive(response, body);
    if (!response.ok) throw buildApiError(body);
    return body;
  }

  async #offlineRequest(endpoint, payload, exchange) {
    if (endpoint === "layers/all") {
      this.layersCache ??= await this.#fetchStaticJson(this.layersUrl, "三维空域图层快照");
      return structuredClone(this.layersCache);
    }
    if (endpoint === "health") {
      return structuredClone(this.scenarios?.health ?? {
        service: "VoxAero",
        status: "ok",
        llm_mode: "static_preview",
      });
    }

    const entry = this.#matchOfflineEntry(endpoint, payload);
    const statusCode = entry?.status_code ?? 422;
    const body = structuredClone(entry?.body ?? {
      status: "out_of_scope",
      mode: "fallback_mock",
      model_called: false,
      model_fallback: false,
      detail: "当前为离线导播预览，仅支持预设演示、一键导播与地点消歧；在本机启动后端可解锁自由输入。",
      thought_steps: [
        { step: 1, role: "action", content: "classify_dispatch" },
        { step: 2, role: "observation", content: "离线导播预览未收录该自由文本指令，请使用界面预设按钮或本地启动后端。" },
      ],
    });
    if (entry?.segment_key && body && typeof body === "object") {
      this.segmentKeys.set(body, entry.segment_key);
    }
    const raw = JSON.stringify(body);
    const response = new Response(raw, {
      status: statusCode,
      headers: { "Content-Type": "application/json" },
    });
    exchange?.receive(response, body);
    if (!response.ok) throw buildApiError(body);
    return body;
  }

  #matchOfflineEntry(endpoint, payload) {
    const scenarios = this.scenarios;
    if (!scenarios) return null;
    if (endpoint === "agent/dispatch") {
      const exact = String(payload?.query ?? "").trim();
      const normalized = normalizeScenarioQuery(exact);
      if (payload?.clarification_token) {
        return ownEntry(scenarios.clarifications, `${payload.clarification_token}::${normalized}`)
          ?? ownEntry(scenarios.clarifications, `${payload.clarification_token}::${exact}`)
          ?? null;
      }
      return ownEntry(scenarios.dispatches, normalized) ?? ownEntry(scenarios.dispatches, exact) ?? null;
    }
    if (endpoint === "agent/confirm-candidate") {
      const key = `${payload?.candidate_token ?? ""}::${payload?.option_id ?? ""}`;
      return ownEntry(scenarios.confirmations, key);
    }
    if (endpoint === "agent/restart-mission") {
      const token = payload?.mission_token ?? "";
      return ownEntry(scenarios.restarts, token) ?? {
        status_code: 200,
        body: { mission_token: token },
      };
    }
    if (endpoint === "agent/replan") {
      return this.#matchOfflineReplan(payload);
    }
    return null;
  }

  #matchOfflineReplan(payload) {
    const segments = this.scenarios?.segments ?? {};
    const type = payload?.emergency_type === "temp_nofly" ? "wind_gust" : String(payload?.emergency_type ?? "");
    const preferredKeys = [
      ...(this.activeSegmentKey && Object.hasOwn(segments, this.activeSegmentKey) ? [this.activeSegmentKey] : []),
      ...Object.keys(segments).filter((key) => key !== this.activeSegmentKey),
    ];
    for (const key of preferredKeys) {
      const segment = ownEntry(segments, key);
      if (!segment) continue;
      if (payload?.mission_token && segment.mission_token && segment.mission_token !== payload.mission_token) {
        continue;
      }
      const matched = segment.checkpoints?.find((cp) => (
        Boolean(ownEntry(cp.emergencies, type)) && closePosition(cp.current_pos, payload?.current_pos)
      ));
      if (matched) {
        const outcome = ownEntry(matched.emergencies, type);
        return {
          status_code: outcome.status_code,
          segment_key: outcome.next_segment_key ?? null,
          body: outcome.body,
        };
      }
    }
    return {
      status_code: 409,
      body: {
        detail: "当前巡航位置未匹配到离线应急检查点，请重置任务后在巡航段重试。",
        thought_steps: [
          { step: 1, role: "action", content: "replan_emergency" },
          { step: 2, role: "observation", content: "当前巡航位置未匹配到离线应急检查点。" },
        ],
      },
    };
  }
}

export const apiClient = new ApiClient();
