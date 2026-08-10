import { spawnSync } from "node:child_process";

function callRuntime(eventName, context) {
  const payload = JSON.stringify({
    ...context,
    hook_event_name: eventName,
    cwd: context?.cwd ?? process.cwd(),
  });
  const result = spawnSync(
    process.platform === "win32" ? "supervised.exe" : "supervised",
    ["adapter", "hook", "--adapter", "cline-sdk"],
    { input: payload, encoding: "utf8", timeout: 10000 },
  );
  if (result.error || result.status !== 0) {
    return { action: "block", reason: "supervised_runtime_unavailable" };
  }
  try {
    return JSON.parse(result.stdout);
  } catch {
    return { action: "block", reason: "supervised_runtime_invalid_output" };
  }
}

const plugin = {
  name: "supervised-project",
  manifest: { capabilities: ["hooks"] },
  hooks: {
    beforeRun(context) {
      return callRuntime("run_start", context);
    },
    afterRun(context) {
      callRuntime("run_end", context);
    },
    beforeModel(context) {
      return callRuntime("before_model", context);
    },
    beforeTool(context) {
      const decision = callRuntime("tool_call_before", context);
      return decision.action === "block"
        ? { skip: true, result: decision.reason ?? "supervised_policy_blocked" }
        : undefined;
    },
    afterTool(context) {
      callRuntime("tool_call_after", context);
    },
    onEvent(context) {
      callRuntime("runtime_event", context);
    },
  },
};

export default plugin;
