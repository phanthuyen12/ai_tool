import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

/**
 * AI Video Studio MCP server.
 *
 * A thin, typed wrapper over the project's REST API (/api/v1). It lets an AI agent
 * (Claude Desktop, Cursor, VS Code, ...) create projects, generate scripts, run the
 * scene image/video pipeline, poll jobs and render the final MP4 by calling tools.
 *
 * Configuration (environment):
 *   AIVS_API_URL     Base URL of the API, e.g. https://tool-veo3.aetrading.vn  (default: http://127.0.0.1:8010)
 *   AIVS_TOKEN       Optional bearer JWT. If omitted, the server logs in on first use
 *   AIVS_EMAIL       Account email used to auto-login
 *   AIVS_PASSWORD    Account password used to auto-login
 */

const API_URL = (process.env.AIVS_API_URL || "http://127.0.0.1:8010").replace(/\/+$/, "");
const API_BASE = `${API_URL}/api/v1`;

let bearerToken: string | null = (process.env.AIVS_TOKEN || "").trim() || null;
let loginPromise: Promise<string> | null = null;

class ApiError extends Error {
  constructor(public status: number, message: string, public body: unknown) {
    super(message);
  }
}

function textJson(value: unknown) {
  return { content: [{ type: "text" as const, text: JSON.stringify(value, null, 2) }] };
}

function errorResult(err: unknown) {
  const message = err instanceof Error ? err.message : String(err);
  return {
    isError: true,
    content: [{ type: "text" as const, text: `Error: ${message}` }],
  };
}

async function login(): Promise<string> {
  if (loginPromise) return loginPromise;
  const email = process.env.AIVS_EMAIL;
  const password = process.env.AIVS_PASSWORD;
  if (!email || !password) {
    throw new ApiError(
      401,
      "Not authenticated. Set AIVS_TOKEN, or AIVS_EMAIL + AIVS_PASSWORD to auto-login.",
      null,
    );
  }
  loginPromise = (async () => {
    const res = await fetch(`${API_BASE}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    });
    if (!res.ok) {
      loginPromise = null;
      const body = await safeJson(res);
      throw new ApiError(res.status, `Login failed (${res.status})`, body);
    }
    const data = (await res.json()) as { access_token: string };
    bearerToken = data.access_token;
    return bearerToken;
  })();
  return loginPromise;
}

async function safeJson(res: Response): Promise<unknown> {
  const text = await res.text();
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

async function request(
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE",
  path: string,
  opts: { query?: Record<string, string | number | boolean | undefined>; body?: unknown } = {},
): Promise<unknown> {
  const url = new URL(`${API_BASE}${path}`);
  if (opts.query) {
    for (const [k, v] of Object.entries(opts.query)) {
      if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, String(v));
    }
  }

  const doFetch = async (): Promise<Response> => {
    const token = bearerToken || (await login());
    const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
    if (opts.body !== undefined) headers["Content-Type"] = "application/json";
    return fetch(url, {
      method,
      headers,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    });
  };

  let res = await doFetch();
  if (res.status === 401 && !process.env.AIVS_TOKEN) {
    // Token expired: drop it and retry once via a fresh login.
    bearerToken = null;
    loginPromise = null;
    res = await doFetch();
  }

  const body = await safeJson(res);
  if (!res.ok) {
    const detail =
      body && typeof body === "object" && "detail" in body
        ? (body as { detail: unknown }).detail
        : body;
    throw new ApiError(res.status, `${method} ${path} -> ${res.status}: ${detail ?? res.statusText}`, body);
  }
  return body;
}

const server = new McpServer({
  name: "ai-video-studio",
  version: "0.1.0",
});

const err = errorResult;
const ok = textJson;

// ---------------------------------------------------------------------------
// Auth / system
// ---------------------------------------------------------------------------
server.tool("health", "Check API, database, Redis, FFmpeg and disk health.", {}, async () => {
  try {
    return ok(await request("GET", "/health"));
  } catch (e) {
    return err(e);
  }
});

server.tool(
  "current_user",
  "Return the authenticated account.",
  {},
  async () => {
    try {
      return ok(await request("GET", "/auth/me"));
    } catch (e) {
      return err(e);
    }
  },
);

// ---------------------------------------------------------------------------
// Projects
// ---------------------------------------------------------------------------
server.tool(
  "list_projects",
  "List projects owned by the current account.",
  {
    status: z.string().optional().describe("Optional status filter"),
    search: z.string().optional().describe("Optional name/topic search"),
  },
  async ({ status, search }) => {
    try {
      return ok(await request("GET", "/projects", { query: { status, search } }));
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "get_project",
  "Get one project by id (settings + scene/video counts).",
  { project_id: z.string() },
  async ({ project_id }) => {
    try {
      return ok(await request("GET", `/projects/${project_id}`));
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "create_project",
  "Create a video project. Aspect ratio drives the model variants (9:16 portrait, 16:9 landscape, 1:1 square).",
  {
    name: z.string().min(1).describe("Project name"),
    topic: z.string().min(1).describe("Topic / script brief"),
    aspect_ratio: z.enum(["9:16", "16:9", "1:1"]).default("9:16"),
    target_duration_seconds: z.number().int().min(4).max(600).default(24),
    image_model: z.string().optional(),
    video_model: z
      .string()
      .optional()
      .describe("e.g. omni-1.2-flash-8s-portrait or veo-3.1-lite-8s-landscape"),
    language: z.string().optional(),
    voice_mode: z.enum(["ai_generated", "external_tts", "silent"]).optional(),
    script_mode: z.enum(["ai_presenter", "literal"]).optional(),
    voice_description: z.string().optional(),
    default_character_id: z.string().optional(),
    default_background_id: z.string().optional(),
    auto_approve_master: z.boolean().optional(),
  },
  async (args) => {
    try {
      return ok(await request("POST", "/projects", { body: args }));
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "update_project",
  "Update project settings (partial). Changing aspect_ratio auto-aligns the model variants.",
  {
    project_id: z.string(),
    patch: z.record(z.unknown()).describe("Fields to update, e.g. {\"video_model\":\"omni-1.2-flash-8s-landscape\"}"),
  },
  async ({ project_id, patch }) => {
    try {
      return ok(await request("PATCH", `/projects/${project_id}`, { body: patch }));
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "clone_project",
  "Duplicate a project (scripts, scenes, prompts and active media). Great for making variants.",
  {
    project_id: z.string(),
    name: z.string().optional().describe("Name for the copy"),
  },
  async ({ project_id, name }) => {
    try {
      return ok(await request("POST", `/projects/${project_id}/clone`, { body: name ? { name } : {} }));
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "delete_project",
  "Delete a project and everything under it.",
  { project_id: z.string() },
  async ({ project_id }) => {
    try {
      await request("DELETE", `/projects/${project_id}`);
      return ok({ deleted: project_id });
    } catch (e) {
      return err(e);
    }
  },
);

// ---------------------------------------------------------------------------
// Script & scenes
// ---------------------------------------------------------------------------
server.tool(
  "generate_script",
  "Generate the script + scenes for a project (AI-written or literal, per project.script_mode).",
  {
    project_id: z.string(),
    force_overwrite_locked: z.boolean().optional(),
  },
  async ({ project_id, force_overwrite_locked }) => {
    try {
      return ok(
        await request("POST", "/scripts/generate", {
          body: { project_id, force_overwrite_locked: force_overwrite_locked ?? false },
        }),
      );
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "list_scenes",
  "List the scenes of a project (active script by default).",
  {
    project_id: z.string(),
    script_id: z.string().optional(),
  },
  async ({ project_id, script_id }) => {
    try {
      return ok(await request("GET", "/scenes", { query: { project_id, script_id } }));
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "update_scene",
  "Edit a scene's title, dialogue, caption, action, trims or transition.",
  {
    scene_id: z.string(),
    patch: z.record(z.unknown()),
  },
  async ({ scene_id, patch }) => {
    try {
      return ok(await request("PATCH", `/scenes/${scene_id}`, { body: patch }));
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "get_scene_prompts",
  "Read the 8-layer image/video prompts of a scene.",
  { scene_id: z.string() },
  async ({ scene_id }) => {
    try {
      return ok(await request("GET", `/scenes/${scene_id}/prompts`));
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "set_scene_prompt",
  "Replace one prompt (image|video) of a scene with new 8-layer JSON.",
  {
    scene_id: z.string(),
    prompt_type: z.enum(["image", "video"]),
    layers_json: z.record(z.unknown()),
    is_manual_override: z.boolean().optional(),
  },
  async ({ scene_id, prompt_type, layers_json, is_manual_override }) => {
    try {
      return ok(
        await request("PUT", `/scenes/${scene_id}/prompts`, {
          body: { prompt_type, layers_json, is_manual_override: is_manual_override ?? true },
        }),
      );
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "generate_scene_image",
  "Queue generation of a scene's still image.",
  { scene_id: z.string(), force: z.boolean().optional(), model_override: z.string().optional() },
  async ({ scene_id, force, model_override }) => {
    try {
      return ok(
        await request("POST", `/scenes/${scene_id}/generate-image`, {
          body: { force: force ?? false, model_override },
        }),
      );
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "approve_scene",
  "Approve a scene's image (required for Scene 1 Master before its video).",
  { scene_id: z.string() },
  async ({ scene_id }) => {
    try {
      return ok(await request("POST", `/scenes/${scene_id}/approve`));
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "generate_scene_video",
  "Queue generation of a scene's video clip. Scenes 2+ open on the previous clip's exact final frame.",
  { scene_id: z.string(), force: z.boolean().optional(), model_override: z.string().optional() },
  async ({ scene_id, force, model_override }) => {
    try {
      return ok(
        await request("POST", `/scenes/${scene_id}/generate-video`, {
          body: { force: force ?? false, model_override },
        }),
      );
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "auto_produce_project",
  "Run the full automatic pipeline: Scene 1 image -> video -> last-frame -> next video ... -> final MP4 render.",
  { project_id: z.string() },
  async ({ project_id }) => {
    try {
      return ok(await request("POST", `/projects/${project_id}/auto-produce`));
    } catch (e) {
      return err(e);
    }
  },
);

// ---------------------------------------------------------------------------
// Jobs
// ---------------------------------------------------------------------------
server.tool(
  "list_jobs",
  "List generation jobs (optionally for one project).",
  { project_id: z.string().optional() },
  async ({ project_id }) => {
    try {
      return ok(await request("GET", "/jobs", { query: { project_id } }));
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "get_job",
  "Get a job's status, progress and result.",
  { job_id: z.string() },
  async ({ job_id }) => {
    try {
      return ok(await request("GET", `/jobs/${job_id}`));
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "cancel_job",
  "Cancel a queued/running job.",
  { job_id: z.string() },
  async ({ job_id }) => {
    try {
      return ok(await request("POST", `/jobs/${job_id}/cancel`));
    } catch (e) {
      return err(e);
    }
  },
);

// ---------------------------------------------------------------------------
// Render / exports
// ---------------------------------------------------------------------------
server.tool(
  "render_project",
  "Compose the final MP4 from the scene clips with FFmpeg.",
  {
    project_id: z.string(),
    burn_subtitles: z.boolean().optional(),
    color_grade: z.boolean().optional(),
    default_transition: z.enum(["none", "fade", "crossfade"]).optional(),
    transition_duration_sec: z.number().optional(),
  },
  async ({ project_id, burn_subtitles, color_grade, default_transition, transition_duration_sec }) => {
    const override: Record<string, unknown> = {};
    if (burn_subtitles !== undefined) override.burn_subtitles = burn_subtitles;
    if (color_grade !== undefined) override.color_grade = color_grade;
    if (default_transition !== undefined) override.default_transition = default_transition;
    if (transition_duration_sec !== undefined) override.transition_duration_sec = transition_duration_sec;
    try {
      return ok(await request("POST", "/renders", { body: { project_id, render_config_override: override } }));
    } catch (e) {
      return err(e);
    }
  },
);

server.tool(
  "list_renders",
  "List rendered MP4s (optionally for one project).",
  { project_id: z.string().optional() },
  async ({ project_id }) => {
    try {
      return ok(await request("GET", "/renders", { query: { project_id } }));
    } catch (e) {
      return err(e);
    }
  },
);

// ---------------------------------------------------------------------------
// Catalog: characters, backgrounds, models
// ---------------------------------------------------------------------------
server.tool("list_characters", "List characters.", {}, async () => {
  try {
    return ok(await request("GET", "/characters"));
  } catch (e) {
    return err(e);
  }
});

server.tool("list_backgrounds", "List backgrounds.", {}, async () => {
  try {
    return ok(await request("GET", "/backgrounds"));
  } catch (e) {
    return err(e);
  }
});

server.tool("list_models", "List available image/video models from Flow2API.", {}, async () => {
  try {
    return ok(await request("GET", "/providers/models"));
  } catch (e) {
    return err(e);
  }
});

async function main() {
  const transport = new StdioServerTransport();
  await server.connect(transport);
}

main().catch((e) => {
  console.error("ai-video-studio-mcp failed to start:", e);
  process.exit(1);
});
