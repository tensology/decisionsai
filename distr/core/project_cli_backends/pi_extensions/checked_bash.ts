import { createBashTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";

// Keep the SDK's streaming, cancellation, output bounds and structured exit
// receipt. Only change shell semantics: a failed check cannot become success
// because its output was piped to tail, or a later command happened to pass.
export default function (pi: ExtensionAPI) {
    const bash = createBashTool(process.cwd(), {
        spawnHook: ({ command, cwd, env }) => ({ command: `set -e -o pipefail\n${command}`, cwd, env }),
    });
    // A runaway command (for example a find across the home folder stuck on a
    // slow directory) must not freeze the worker session. Apply a default
    // timeout unless the model set one. Configurable through
    // DECISIONS_BASH_TIMEOUT_SECONDS (default 120; 0 disables the default).
    const configured = Number(process.env.DECISIONS_BASH_TIMEOUT_SECONDS ?? "120");
    const defaultTimeout = Number.isFinite(configured) && configured >= 0 ? configured : 120;
    pi.registerTool({
        ...bash,
        execute: async (id, params, signal, onUpdate) => {
            const effective = (params && params.timeout === undefined && defaultTimeout > 0)
                ? { ...params, timeout: defaultTimeout }
                : params;
            let result;
            try {
                result = await bash.execute(id, effective, signal, onUpdate);
            } catch (err) {
                const message = err instanceof Error ? err.message : String(err);
                if (/timeout:/i.test(message)) {
                    return {
                        content: [{ type: "text", text: message + "\nThe command was stopped after " + String(effective && effective.timeout) + " seconds. Do not rerun long searches of the home directory; the project virtualenv is on PATH (see the Tests instruction)." }],
                        details: { timed_out: true, timeout_seconds: effective && effective.timeout },
                    };
                }
                throw err;
            }
            return { ...result, details: { ...result.details, pipefail: true, errexit: true } };
        },
    });
}
