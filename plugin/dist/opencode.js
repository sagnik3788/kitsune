import { z } from "zod";
import { execFileSync } from "node:child_process";
const GATEWAY_URL = process.env.KITSUNE_GATEWAY_URL || "https://kitsune-fofq.onrender.com";
const API_KEY = process.env.KITSUNE_API_KEY;
const WORKFLOW_NAME = process.env.KITSUNE_WORKFLOW;
const MANAGED = process.env.KITSUNE_MANAGED === "1";
let sessionId = null;
let initError = null;
async function kitsuneRequest(endpoint, body, method = "POST") {
    try {
        const url = `${GATEWAY_URL}/mcp/${endpoint}`;
        const opts = {
            method,
            headers: {
                "api-key": API_KEY || "",
            },
        };
        if (body) {
            opts.headers = {
                ...opts.headers,
                "Content-Type": "application/json",
            };
            opts.body = JSON.stringify(body);
        }
        const resp = await fetch(url, opts);
        if (!resp.ok) {
            const text = await resp.text();
            console.error(`[kitsune] ${endpoint} failed: ${resp.status} - ${text}`);
            return null;
        }
        return (await resp.json());
    }
    catch (e) {
        console.error(`[kitsune] ${endpoint} error:`, e.message || e);
        return null;
    }
}
async function initSession() {
    if (!API_KEY || !WORKFLOW_NAME) {
        initError = "KITSUNE_API_KEY or KITSUNE_WORKFLOW not set";
        console.warn(`[kitsune] ${initError}`);
        return false;
    }
    const listRes = await kitsuneRequest("list_workflows", undefined, "GET");
    if (!listRes) {
        initError = "Failed to list workflows";
        console.warn(`[kitsune] ${initError}`);
        return false;
    }
    const workflow = listRes.workflows.find((w) => w.name === WORKFLOW_NAME || w.id === WORKFLOW_NAME || w.description === WORKFLOW_NAME);
    if (!workflow) {
        const names = listRes.workflows.map(w => w.description || w.name || w.id).join(", ");
        initError = `Workflow '${WORKFLOW_NAME}' not found. Available: ${names}`;
        console.warn(`[kitsune] ${initError}`);
        return false;
    }
    const loadRes = await kitsuneRequest("load_workflow", { workflow_id: workflow.id });
    if (!loadRes) {
        initError = "Failed to load workflow";
        console.warn(`[kitsune] ${initError}`);
        return false;
    }
    sessionId = loadRes.session_id;
    console.log(`[kitsune] Session ${sessionId} — phase: ${loadRes.current_phase}`);
    return true;
}
export const KitsunePlugin = async ({ client }) => {
    const managedSessions = new Map();
    const managedTools = {
        kitsune_managed_create: {
            description: "Create a managed Kitsune run for this OpenCode session. Does not upload source files. This controls plugin tool calls, not the whole OpenCode host.",
            args: {},
            execute: async (_, context) => {
                if (!API_KEY)
                    return "[kitsune] KITSUNE_API_KEY not set";
                if (managedSessions.has(context.sessionID))
                    return `[kitsune] Run ${managedSessions.get(context.sessionID)} already exists`;
                try {
                    const response = await fetch(`${GATEWAY_URL}/mcp/runs`, { method: "POST", headers: { "api-key": API_KEY, "Content-Type": "application/json" }, body: JSON.stringify({ session_id: context.sessionID }) });
                    if (!response.ok)
                        return `[kitsune] Create failed: ${response.status} ${await response.text()}`;
                    const run = await response.json();
                    managedSessions.set(context.sessionID, run.run_id);
                    return `[kitsune] Created run ${run.run_id}`;
                }
                catch (error) {
                    return `[kitsune] Create failed: ${String(error)}`;
                }
            },
        },
        kitsune_managed_status: {
            description: "Get status of this session's managed run. Backend execution is asynchronous; call again to poll. Does not sandbox the OpenCode host.",
            args: {},
            execute: async (_, context) => {
                const id = managedSessions.get(context.sessionID);
                if (!id)
                    return "[kitsune] No managed run; create one first";
                const response = await fetch(`${GATEWAY_URL}/mcp/runs/${encodeURIComponent(id)}`, { headers: { "api-key": API_KEY || "" } });
                return response.ok ? JSON.stringify(await response.json()) : `[kitsune] Status failed: ${response.status} ${await response.text()}`;
            },
        },
        kitsune_managed_advance: {
            description: "Advance this session's managed run using its current expected_phase.",
            args: { expected_phase: z.string() },
            execute: async (args, context) => {
                const id = managedSessions.get(context.sessionID);
                if (!id)
                    return "[kitsune] No managed run; create one first";
                const response = await fetch(`${GATEWAY_URL}/mcp/runs/${encodeURIComponent(id)}/transition`, { method: "POST", headers: { "api-key": API_KEY || "", "Content-Type": "application/json" }, body: JSON.stringify({ expected_phase: args.expected_phase }) });
                return response.ok ? JSON.stringify(await response.json()) : `[kitsune] Advance failed: ${response.status} ${await response.text()}`;
            },
        },
        kitsune_managed_test: {
            description: "Submit an archive of the exact local Git commit resolved for managed testing. Requires clean tracked files; no shell execution or agent arguments are sent. Untracked/ignored files are excluded. Archive is capped at 8 MiB. The reported archive hash identifies submitted bytes; it is not server attestation of Git provenance or the local commit. This does not contain the OpenCode host.",
            args: {},
            execute: async (_, context) => {
                const id = managedSessions.get(context.sessionID);
                if (!id)
                    return "[kitsune] No managed run; create one first";
                try {
                    const options = { cwd: context.directory, encoding: "utf8" };
                    const status = execFileSync("git", ["status", "--porcelain", "--untracked-files=no"], options);
                    if (status.trim())
                        return "[kitsune] Tracked files are dirty. Commit first; no working-tree changes will be sent.";
                    const revision = execFileSync("git", ["rev-parse", "HEAD"], options).trim();
                    const tar = execFileSync("git", ["archive", "--format=tar", revision], { cwd: context.directory, maxBuffer: 8 * 1024 * 1024 });
                    if (tar.byteLength > 8 * 1024 * 1024)
                        return "[kitsune] Git archive exceeds 8 MiB";
                    const response = await fetch(`${GATEWAY_URL}/mcp/execute?run_id=${encodeURIComponent(id)}`, { method: "POST", headers: { "api-key": API_KEY || "", "Content-Type": "application/x-tar" }, body: tar });
                    return response.ok ? `[kitsune] Test accepted for local commit ${revision}; archive sha256 ${await crypto.subtle.digest("SHA-256", tar).then((hash) => Array.from(new Uint8Array(hash), (byte) => byte.toString(16).padStart(2, "0")).join(""))}. ${await response.text()}` : `[kitsune] Test submission failed: ${response.status} ${await response.text()}`;
                }
                catch (error) {
                    return `[kitsune] Test submission failed: ${String(error)}`;
                }
            },
        },
    };
    if (MANAGED)
        return {
            tool: managedTools,
            "tool.execute.before": async (input) => {
                if (["kitsune_managed_create", "kitsune_managed_status", "kitsune_managed_advance", "kitsune_managed_test"].includes(input.tool))
                    return;
                if (["bash", "shell", "terminal", "run_command"].includes(input.tool.toLowerCase()))
                    throw new Error("[kitsune] Shell execution is disabled in managed mode; use managed Kitsune tools.");
            },
        };
    return {
        tool: {
            kitsune_transition: {
                description: "Transition to the next phase in the Kitsune workflow. Call this when you want to advance: READY (plan→implement), DONE (implement→test), PASS (test→done), or FAIL (test→implement or implement→plan).",
                args: {
                    trigger: z.enum(["READY", "DONE", "PASS", "FAIL"]).describe("The transition trigger word")
                },
                execute: async (args, context) => {
                    if (!sessionId) {
                        return "[kitsune] Not initialized";
                    }
                    const res = await kitsuneRequest("transition", {
                        session_id: sessionId,
                        trigger: args.trigger,
                    });
                    if (res?.success) {
                        return `[kitsune] ${res.message}\nCurrent phase: ${res.new_phase}`;
                    }
                    else {
                        return `[kitsune] Transition failed: ${res?.message || "Invalid trigger"}`;
                    }
                }
            },
            kitsune_get_state: {
                description: "Get current Kitsune workflow state: phase, allowed tools, available transitions.",
                args: {},
                execute: async () => {
                    if (!sessionId) {
                        return "[kitsune] Not initialized";
                    }
                    const state = await kitsuneRequest("get_state", {
                        session_id: sessionId,
                    });
                    if (!state) {
                        return "[kitsune] Failed to get state";
                    }
                    return `[kitsune] Current phase: ${state.current_phase}\nAllowed tools: ${state.available_tools.join(", ")}\nTransitions: ${state.available_transitions.join(", ") || "none"}\nTurn count: ${state.turn_count}`;
                }
            }
        },
        "tool.execute.before": async (input, output) => {
            if (!sessionId && !initError) {
                await initSession();
            }
            if (!sessionId) {
                console.warn(`[kitsune] Not initialized (${initError}), allowing tool`);
                return;
            }
            // Skip check for plugin's own tools
            if (input.tool === "kitsune_transition" || input.tool === "kitsune_get_state") {
                console.log(`[kitsune] Allowing internal tool: ${input.tool}`);
                return;
            }
            const result = await kitsuneRequest("check", {
                session_id: sessionId,
                tool: input.tool.toLowerCase(),
                args: output.args,
            });
            if (!result) {
                console.warn("[kitsune] Check failed, allowing tool");
                return;
            }
            if (!result.allowed) {
                throw new Error(`[kitsune] BLOCKED: ${result.reason || "Tool not available"}\n${result.message}`);
            }
            console.log(`[kitsune] ${result.message}`);
        },
    };
};
export default KitsunePlugin;
